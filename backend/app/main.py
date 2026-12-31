"""FastAPI app — AetherField backend.

API never returns geometry (treated as identifying). Server binds to
127.0.0.1 only. Never auto-approves/rejects.
"""

from __future__ import annotations

import json
import logging
from datetime import date, timedelta
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from app.adapters import get_adapter
from app.adapters.sentinel2 import Sentinel2Adapter
from app.deps import settings
from app.indicators import (
    compute_crop_presence,
    compute_ndvi_anomaly,
    compute_peer_percentile,
    compute_rainfall_deficit,
    compute_sar_change,
    compute_soil_moisture_anomaly,
    season_to_date_window,
)
from app.schema import (
    BatchScoreRequest,
    BatchScoreResponse,
    ClaimInput,
    ClaimOutput,
    HealthResponse,
    IndicatorOutput,
    ReasonCode,
    ValidateRequest,
    ValidationSummary,
)
from app.scoring import (
    CROP_NOT_DETECTED_NOTE,
    compute_confidence,
    compute_evidence_stress_index,
    compute_flag,
    compute_reason_codes,
    compute_review_priority,
    crop_not_detected_code,
    insufficient_evidence_code,
    rainfall_deficit_flag,
    scene_age_stale_code,
)
from app.validation import RecheckRecord, validation_summary

app = FastAPI(title="AetherField", version="0.1.0")
logger = logging.getLogger("aetherfield.api")


# ---------------------------------------------------------------------------
# Error handlers — never leak claim details or geometry to the client or logs
# ---------------------------------------------------------------------------


@app.exception_handler(RequestValidationError)
async def _validation_error_handler(request: Request, exc: RequestValidationError):
    """Return field locations only. Never echo the request body (may hold claim data/geometry)."""
    errors = [
        {
            "loc": list(err.get("loc", ())),
            "type": err.get("type", "value_error"),
            "msg": err.get("msg", "Invalid value"),
        }
        for err in exc.errors()
    ]
    return JSONResponse(status_code=422, content={"detail": errors})


@app.exception_handler(Exception)
async def _unhandled_error_handler(request: Request, exc: Exception):
    """Generic 500 body. Log only the exception class name, never its message."""
    logger.error("Unhandled error on %s: %s", request.url.path, type(exc).__name__)
    return JSONResponse(status_code=500, content={"detail": "Internal server error"})


# ---------------------------------------------------------------------------
# Core scoring pipeline
# ---------------------------------------------------------------------------


def _load_baseline(npy_name: str, fallback: float) -> float:
    """Load a SYNTHETIC baseline raster mean/median from backend/data/samples/."""
    from pathlib import Path

    import numpy as np

    path = Path(__file__).resolve().parents[1] / "data" / "samples" / npy_name
    if path.exists():
        try:
            arr = np.load(path)
            return round(float(np.median(arr)), 4)
        except Exception:
            pass
    return fallback


def _load_claims_store() -> list[dict]:
    """Load SYNTHETIC claims CSV as a peer-store of claim dicts (no geometry in output)."""
    import csv
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "data" / "SYNTHETIC_claims.csv"
    claims: list[dict] = []
    if not path.exists():
        return claims
    with open(path, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            # parse geometry JSON string
            try:
                row["geometry"] = json.loads(row["geometry"])
            except Exception:
                row["geometry"] = {"type": "Point", "coordinates": [0, 0]}
            row["claimed_loss_pct"] = float(row["claimed_loss_pct"])
            claims.append(row)
    return claims


def _build_peer_group(claim: dict, claims_store: list[dict]) -> list[dict]:
    """Peer group: same crop + village + season; widen to taluka if below min size.

    Returns list of peer dicts with a stress_outcome per peer (computed by the
    same offline pipeline) so the percentile is real, not hardcoded 50.
    """
    crop, season, village, taluka = claim["crop"], claim["season"], claim["village"], claim["taluka"]
    own_id = claim.get("claim_id")
    same_village = [
        p
        for p in claims_store
        if p.get("claim_id") != own_id
        and p.get("crop") == crop
        and p.get("season") == season
        and p.get("village") == village
    ]
    if len(same_village) < settings.PEER_GROUP_MIN_SIZE:
        same_village = [
            p
            for p in claims_store
            if p.get("claim_id") != own_id
            and p.get("crop") == crop
            and p.get("season") == season
            and p.get("taluka") == taluka
        ]
    # Attach stress_outcome per peer using the NDVI outcome only (offline).
    # Peers with invalid NDVI (for example SAR-only plots) have no score and
    # are excluded from the peer pool.
    peers = []
    for p in same_village:
        try:
            stress = _peer_stress(p)
        except Exception:
            continue
        if stress is None:
            continue
        peers.append({**p, "stress_outcome": stress})
    return peers


def _peer_stress(peer: dict) -> float | None:
    """Recompute a peer's NDVI outcome stress offline (cheap, no network).

    Returns None when NDVI is invalid: without a SAR baseline, absolute sigma0
    must not produce a peer stress value, so that peer is excluded.
    """
    from app.indicators import compute_ndvi_anomaly

    # Always offline stub here: peer stress recompute is cheap and never hits the network.
    s2 = Sentinel2Adapter()
    s2_stat = s2.compute_statistic(peer["geometry"], date(2026, 1, 1), date(2026, 12, 31))
    cf = 0.0
    if s2_stat.note and "cloud_fraction=" in s2_stat.note:
        try:
            cf = float(s2_stat.note.split("cloud_fraction=")[1].split(";")[0])
        except Exception:
            cf = 0.0
    ndvi_ind = compute_ndvi_anomaly(peer, s2_stat.value or 0.0, 0.55, cf, clear_fraction=1.0 - cf)
    ndvi_valid = bool(ndvi_ind.provenance.get("ndvi_valid", True))
    if not ndvi_valid:
        return None
    cp = compute_crop_presence(
        peer,
        s2_stat.value or 0.0,
        None,
        date(2026, 6, 15),
        ndvi_valid=ndvi_valid,
    )
    if not cp.provenance.get("crop_detected", False):
        # Low vegetation is not stress evidence: excluded from the peer pool.
        return None
    stress = compute_evidence_stress_index(ndvi_ind.stress, None, cf, ndvi_valid=True)
    return None if stress is None else float(stress)


def _scene_age_band(days: int | None) -> str | None:
    if days is None:
        return None
    if days <= 10:
        return "0-10d"
    if days <= 20:
        return "11-20d"
    if days <= 30:
        return "21-30d"
    return "over-30d"


def _cap_confidence(confidence: str, cap: str) -> str:
    rank = {"low": 0, "medium": 1, "high": 2}
    return cap if rank.get(confidence, 0) > rank.get(cap, 0) else confidence


def score_claim(
    claim: ClaimInput,
    peer_group: list[dict] | None = None,
    peer_group_label: str | None = None,
) -> ClaimOutput:
    claim_dict = claim.model_dump()

    offline_flags: list[str] = []

    def _merge_sample_label(ind: IndicatorOutput, adapter_prov: dict | None) -> IndicatorOutput:
        """Merge adapter provenance into the indicator.

        Real adapters contribute their real source and acquisition date (no
        "sample" key). Offline stubs / live fallbacks carry "sample":
        SYNTHETIC / OFFLINE SAMPLE, which is also added to data_quality_note.
        """
        if adapter_prov:
            ind.provenance = {**ind.provenance, **adapter_prov}
            if adapter_prov.get("sample"):
                offline_flags.append(adapter_prov["sample"])
        return ind

    # --- Indicators ---
    # I1 NDVI (from Sentinel-2 adapter). Scene matching rule: search the claim
    # lookback window [claim_date - S2_CLAIM_LOOKBACK_DAYS, claim_date]; the
    # adapter never uses a scene dated after the claim date.
    s2 = get_adapter("sentinel2")
    s2_start = claim.claim_date - timedelta(days=max(0, int(settings.S2_CLAIM_LOOKBACK_DAYS)))
    s2_stat = s2.compute_statistic(claim.geometry, s2_start, claim.claim_date)
    s2_prov = s2_stat.provenance or {}
    ndvi_season = s2_stat.value or 0.0
    # cloud_fraction parsed from note or provenance
    cloud_fraction = 0.0
    if s2_stat.note and "cloud_fraction=" in s2_stat.note:
        try:
            cloud_fraction = float(s2_stat.note.split("cloud_fraction=")[1].split(";")[0])
        except Exception:
            cloud_fraction = 0.0
    # clear pixel fraction: prefer explicit provenance, else 1 - cloud_fraction
    clear_fraction: float | None = None
    try:
        prov_clear = (s2_stat.provenance or {}).get("clear_fraction")
        if prov_clear is not None:
            clear_fraction = float(prov_clear)
    except (TypeError, ValueError):
        clear_fraction = None
    if clear_fraction is None:
        clear_fraction = max(0.0, min(1.0, 1.0 - cloud_fraction))

    # baseline NDVI: real taluka-level baseline where one exists (two pilot
    # talukas only, from the c1 COG build), matched to the NDVI scene's DOY
    # (not the claim DOY). Fall back to the claim date only when no real scene
    # date exists (for example, an offline/synthetic NDVI result).
    baseline_ref_date = claim.claim_date
    baseline_ref_basis = "claim_date_fallback"
    ndvi_scene_date: str | None = None
    scene_age_days: int | None = None
    if not s2_prov.get("sample"):
        raw_acq = s2_prov.get("acquisition_date")
        if raw_acq:
            try:
                acq_date = date.fromisoformat(str(raw_acq)[:10])
                baseline_ref_date = acq_date
                baseline_ref_basis = "ndvi_scene_acquisition_date"
                ndvi_scene_date = acq_date.isoformat()
                prov_age = s2_prov.get("scene_age_days")
                scene_age_days = int(prov_age) if prov_age is not None else max(0, (claim.claim_date - acq_date).days)
            except (ValueError, TypeError):
                baseline_ref_date = claim.claim_date
                baseline_ref_basis = "claim_date_fallback"
    scene_age_band = _scene_age_band(scene_age_days)
    baseline_info: dict | None = None
    baseline_lookup = getattr(s2, "baseline_for", None)
    if callable(baseline_lookup):
        try:
            found = baseline_lookup(
                claim.geometry,
                baseline_ref_date,
                reference_basis=baseline_ref_basis,
            )
        except TypeError:
            try:
                found = baseline_lookup(claim.geometry, baseline_ref_date)
            except TypeError:
                try:
                    found = baseline_lookup(claim.geometry)
                except Exception:
                    found = None
            except Exception:
                found = None
        except Exception:
            found = None
        if found is not None:
            ndvi_baseline, baseline_info = found
            if baseline_info is not None:
                baseline_info.setdefault("baseline_reference_date", baseline_ref_date.isoformat())
                baseline_info.setdefault("baseline_reference_basis", baseline_ref_basis)
                baseline_info.setdefault("baseline_reference_doy", baseline_ref_date.timetuple().tm_yday)
        else:
            ndvi_baseline = s2.compute_baseline_ndvi()
    else:
        ndvi_baseline = s2.compute_baseline_ndvi()
    baseline_spread = baseline_info.get("baseline_spread") if baseline_info else None
    ndvi_ind = _merge_sample_label(
        compute_ndvi_anomaly(
            claim_dict,
            ndvi_season,
            ndvi_baseline,
            cloud_fraction,
            baseline_spread,
            clear_fraction=clear_fraction,
        ),
        s2_stat.provenance,
    )
    # Stage 0 age bands: 0-10d no cap, 11-20d cap medium, 21-30d cap low +
    # SCENE_AGE_STALE, older than 30d context only (never scored).
    if scene_age_days is not None:
        ndvi_ind.provenance["ndvi_scene_age_days"] = scene_age_days
        ndvi_ind.provenance["ndvi_scene_age_band"] = scene_age_band
        ndvi_ind.provenance["ndvi_scene_date"] = ndvi_scene_date
    max_scene_age = int(settings.S2_SCENE_MAX_AGE_DAYS)
    if scene_age_days is not None and scene_age_days > max_scene_age:
        rejected = ndvi_ind.value
        ndvi_ind.provenance["ndvi_valid"] = False
        ndvi_ind.provenance["ndvi_rejected_value"] = rejected
        ndvi_ind.provenance["scene_age_rule"] = f"over {max_scene_age} days: context only, never scored"
        ndvi_ind.type = "context"
        ndvi_ind.stress = None
        ndvi_ind.anomaly = None
        ndvi_ind.quality = "poor"
        ndvi_ind.note = (
            f"NDVI CONTEXT ONLY: scene is {scene_age_days} days old "
            f"(over the {max_scene_age}-day cap); never scored; "
            f"{ndvi_ind.note or ''}"
        )
    ndvi_valid = bool(ndvi_ind.provenance.get("ndvi_valid", True))
    baseline_quality_note: str | None = None
    # In live mode, every NDVI anomaly carries its baseline status: real (limited)
    # inside a pilot taluka, or SYNTHETIC - NOT FOR INTERPRETATION everywhere else.
    if settings.ADAPTER_MODE == "live":
        if baseline_info is not None:
            marker = str(baseline_info.get("baseline_label") or "BASELINE REAL (limited)")
            ndvi_ind.provenance["baseline_status"] = marker
            for key in (
                "baseline_source",
                "baseline_level",
                "baseline_taluka",
                "baseline_n_years",
                "baseline_years",
                "baseline_collection",
                "baseline_limitations",
                "baseline_spread",
                "baseline_iqr",
                "baseline_crop_masked",
                "baseline_window",
                "baseline_window_match",
                "baseline_window_years",
                "baseline_window_obs",
                "baseline_window_fallback",
                "baseline_window_reason",
                "baseline_reference_date",
                "baseline_reference_basis",
                "baseline_reference_doy",
            ):
                if baseline_info.get(key) is not None:
                    ndvi_ind.provenance[key] = baseline_info[key]
            ndvi_ind.note = f"{marker}; {ndvi_ind.note}" if ndvi_ind.note else marker
            baseline_quality_note = (
                f"NDVI baseline: {marker} (taluka-level normal, not per-plot, limited; "
                "anomaly must exceed the baseline interannual SD to count as loss; "
                f"baseline window: {baseline_info.get('baseline_window') or 'whole season'})"
            )
            if baseline_info.get("baseline_window_fallback"):
                baseline_quality_note += f"; DOY window fallback: {baseline_info.get('baseline_window_reason')}"
        elif not getattr(s2, "has_real_baseline", False):
            marker = "BASELINE SYNTHETIC - NOT FOR INTERPRETATION"
            if not (s2_stat.provenance or {}).get("sample"):
                ndvi_ind.provenance["baseline_source"] = (
                    "SYNTHETIC / OFFLINE SAMPLE baseline raster (no real Sentinel-2 baseline for this location yet)"
                )
            ndvi_ind.provenance["baseline_status"] = marker
            ndvi_ind.note = f"{marker}; {ndvi_ind.note}" if ndvi_ind.note else marker
            offline_flags.append(f"NDVI anomaly: {marker}")

    # I2 SAR — live Sentinel-1 GRD COG context (pilot talukas only). Scenes are
    # searched from claim_date - S1_CLAIM_LOOKBACK_DAYS up to the claim date; no
    # scene after the claim date is used. No SAR baseline yet: absolute sigma0
    # is CONTEXT ONLY and must not produce a stress value. A value near or below
    # the noise floor is UNRELIABLE, never a loss signal; a failed read falls
    # back to the labelled stub (missing evidence).
    s1 = get_adapter("sentinel1")
    s1_start = claim.claim_date - timedelta(days=max(0, int(settings.S1_CLAIM_LOOKBACK_DAYS)))
    s1_stat = s1.compute_statistic(claim.geometry, s1_start, claim.claim_date)
    sar_prov = s1_stat.provenance or {}
    sar_is_stub = bool(sar_prov.get("sample")) or not getattr(s1, "live", False)
    sar_valid = bool(sar_prov.get("sar_valid", True))
    sar_real_usable = (not sar_is_stub) and sar_valid and s1_stat.value is not None
    sar_ind = _merge_sample_label(compute_sar_change(claim_dict, s1_stat.value if sar_real_usable else None), sar_prov)
    scene = sar_prov.get("item_id")
    acq = sar_prov.get("acquisition_date")
    vv_db = sar_prov.get("vv_db")
    vh_db = sar_prov.get("vh_db")
    if not sar_is_stub and not sar_valid:
        # Near or below the noise floor: unreliable, never a loss signal.
        sar_ind.value = None
        sar_ind.anomaly = None
        sar_ind.stress = None
        sar_ind.type = "context"
        sar_ind.quality = "poor"
        sar_ind.provenance["evidence_role"] = (
            "SAR context only (unreliable near/below noise floor; never a loss signal)"
        )
        sar_ind.note = (
            "SAR UNRELIABLE: "
            f"VV={vv_db} dB, VH={vh_db} dB; scene={scene}; date={acq}; "
            f"{s1_stat.note or 'near or below noise floor'}; shown as context only, "
            "never a loss signal"
        )
    elif sar_real_usable:
        # Real SAR, no baseline yet: context only (never an outcome stress).
        sar_ind.type = "context"
        sar_ind.value = float(s1_stat.value)
        sar_ind.anomaly = None
        sar_ind.stress = None
        sar_ind.provenance["evidence_role"] = "SAR context only (no SAR baseline; absolute sigma0 not scored)"
        sar_ind.note = (
            "SAR context only (no SAR baseline; absolute sigma0 not scored): "
            f"VV={vv_db} dB, VH={vh_db} dB; scene={scene}; date={acq}" + (f"; {s1_stat.note}" if s1_stat.note else "")
        )

    # I3 Rainfall (context) — use the claim SEASON-TO-DATE window, never a
    # single day. Minimum window RAINFALL_MIN_WINDOW_DAYS (default 30 days); a
    # shorter window gives no deficit. The anomaly is relative to CHIRPS's own
    # climatology (CHIRPS v3 normal, default 1991-2020) for the SAME window.
    # In live mode the normal comes from CHIRPS v3 range reads. If it is
    # unavailable, no anomaly is computed (never a synthetic normal mixed with
    # real CHIRPS mm). Offline mode keeps the SYNTHETIC baseline and discloses it.
    ch = get_adapter("chirps")
    rain_start, rain_end = season_to_date_window(claim.crop, claim.season, claim.claim_date)
    rain_days = (rain_end - rain_start).days + 1
    rain_min_days = max(1, int(settings.RAINFALL_MIN_WINDOW_DAYS))
    rain_window_ok = rain_days >= rain_min_days
    rain_is_live = bool(getattr(ch, "live", False))
    ch_stat = None
    rain_season: float | None = None
    rain_normal: float | None = None
    normal_prov: dict = {}
    rain_observation_real = False
    if rain_window_ok:
        ch_stat = ch.compute_statistic(claim.geometry, rain_start, rain_end)
        rain_season = ch_stat.value or 0.0
        rain_observation_real = rain_is_live and not (ch_stat.provenance or {}).get("sample")
        if rain_observation_real:
            try:
                rain_normal, normal_prov = ch.compute_normal(claim.geometry, rain_start, rain_end)
            except Exception:
                rain_normal = None
                normal_prov = {}
    rain_normal_is_synthetic = False
    if rain_window_ok and rain_normal is None and not rain_is_live:
        rain_normal = _load_baseline("SYNTHETIC_chirps_baseline_sample.npy", (rain_season or 0.0) * 1.6)
        rain_normal_is_synthetic = True
    if ch_stat is not None:
        rain_prov = ch_stat.provenance
    elif not rain_is_live:
        # Offline short-window case: no CHIRPS call, still disclose the sample.
        rain_prov = {
            "source": "CHIRPS v3",
            "adapter": "chirps",
            "sample": "SYNTHETIC / OFFLINE SAMPLE",
        }
    else:
        rain_prov = {"source": "CHIRPS v3", "adapter": "chirps"}
    rain_ind = _merge_sample_label(
        compute_rainfall_deficit(claim_dict, rain_season, rain_normal, window_days=rain_days),
        rain_prov,
    )
    rain_ind.provenance.update(
        {
            "window_start": rain_start.isoformat(),
            "window_end": rain_end.isoformat(),
            "window_days": rain_days,
            "rainfall_min_window_days": rain_min_days,
            "rainfall_window_ok": rain_window_ok,
        }
    )
    if rain_observation_real and normal_prov:
        rain_ind.provenance.update(
            {
                "normal_source": "CHIRPS v3 climatology",
                "normal_period": normal_prov.get("baseline_period"),
                "normal_years_count": normal_prov.get("baseline_years_count"),
                "normal_missing_years": normal_prov.get("baseline_missing_years", []),
                "normal_data_status": normal_prov.get("baseline_data_status"),
            }
        )
    elif rain_observation_real and rain_normal is None and rain_window_ok:
        offline_flags.append("rainfall anomaly: CHIRPS climatology normal unavailable — not computed")
    if rain_normal_is_synthetic and ch_stat is not None and not (ch_stat.provenance or {}).get("sample"):
        rain_ind.provenance["baseline_source"] = "SYNTHETIC / OFFLINE SAMPLE baseline raster (offline mode)"
        offline_flags.append("rainfall baseline: SYNTHETIC / OFFLINE SAMPLE")

    # I4 Soil moisture (NISAR, fallback ERA5-Land on poor OR marginal/beta quality)
    sm_source = "NISAR L4"
    sm_stat = None
    try:
        ns = get_adapter("nisar")
        ns_stat = ns.compute_statistic(claim.geometry, claim.claim_date, claim.claim_date)
        sm_val = ns_stat.value or 0.0
    except Exception:
        ns_stat = None
        sm_val = 0.0
    # fall back when NISAR unavailable OR poor OR marginal/beta-quality
    if ns_stat is None or ns_stat.quality in ("poor", "marginal"):
        ea = get_adapter("era5")
        ea_stat = ea.compute_statistic(claim.geometry, claim.claim_date, claim.claim_date)
        sm_val = ea_stat.value or 0.0
        sm_stat = ea_stat
        sm_source = "ERA5-Land"
    else:
        sm_stat = ns_stat
    sm_baseline = _load_baseline("SYNTHETIC_era5_baseline_sample.npy", 0.34)
    sm_ind = _merge_sample_label(
        compute_soil_moisture_anomaly(claim_dict, sm_val, sm_baseline, source=sm_source), sm_stat.provenance
    )

    # I5 Crop presence (heuristic) — built on NDVI (may be offline sample)
    cp_ind = _merge_sample_label(
        compute_crop_presence(
            claim_dict,
            ndvi_phenology_score=ndvi_season,
            land_cover_hint=None,
            claim_date=claim.claim_date,
            ndvi_valid=ndvi_valid,
        ),
        s2_stat.provenance,
    )
    crop_detected = bool(cp_ind.provenance.get("crop_detected", cp_ind.stress is not None and cp_ind.stress < 1.0))
    crop_not_detected = bool(ndvi_valid and not crop_detected)

    # --- Scoring ---
    stress_ndvi = ndvi_ind.stress
    stress_sar = sar_ind.stress
    # Insufficient evidence: invalid NDVI has no baseline-backed outcome
    # evidence. Low vegetation (CROP_NOT_DETECTED) is also not stress evidence.
    # SAR has no baseline yet, so absolute sigma0 is context only and cannot
    # replace NDVI. Never stress 0, never flagged or cleared -> needs human
    # review. Soil moisture is context only and is still a stub.
    sar_only = bool(not ndvi_valid and sar_real_usable)
    insufficient_evidence = bool(not ndvi_valid)
    no_evidence = bool(insufficient_evidence or crop_not_detected)
    no_evidence_reason = None
    if no_evidence:
        no_evidence_reason = "LOW_VEGETATION" if crop_not_detected else "CLOUD_OR_INSUFFICIENT_EVIDENCE"
        stress_outcome = None
        evidence_stress_index = None
        conflict = False
        peer_percentile = None
        peer_widened = False
        peer_note = (
            "insufficient evidence; peer comparison not run"
            if insufficient_evidence
            else "crop not confirmed (low vegetation); peer comparison not run"
        )
        confidence = "low"
        flagged = False
        review_priority = "high"
        if insufficient_evidence:
            reason_codes = [insufficient_evidence_code()]
        else:
            reason_codes = [crop_not_detected_code()]
        if rainfall_deficit_flag(rain_ind.stress):
            reason_codes.append(
                ReasonCode(
                    code="RAINFALL_DEFICIT",
                    label_en="Rainfall deficit",
                    label_mr="पावसाची कमतरता",
                )
            )
    else:
        # Outcome evidence stress: baseline-backed NDVI only. SAR absolute
        # sigma0 is context and never enters the score, so no SAR conflict.
        stress_outcome = compute_evidence_stress_index(stress_ndvi, stress_sar, cloud_fraction, ndvi_valid=ndvi_valid)
        evidence_stress_index = int(round(stress_outcome * 100))
        conflict = False

        # I6 Peer comparison — the plot's OWN outcome evidence stress ranked
        # among its peers (same scale as evidence_stress_index / 100; self
        # excluded).
        if peer_group is None:
            claims_store = _load_claims_store()
            peer_group = _build_peer_group(claim_dict, claims_store)
        else:
            peer_group = [
                p
                for p in peer_group
                if p.get("claim_id") != claim_dict.get("claim_id") and p.get("stress_outcome") is not None
            ]
        peer_percentile, peer_widened, peer_note = compute_peer_percentile(
            claim_dict,
            peer_group,
            stress_outcome,
        )

        # peer group widened below min size also lowers confidence
        confidence = compute_confidence(
            cloud_fraction=cloud_fraction,
            ndvi_sar_conflict_flag=conflict,
            plot_size_vs_resolution_ok=True,
            nisar_beta=(sm_source == "NISAR L4"),
            data_available=True,
        )
        if peer_widened and peer_percentile is None:
            # no valid peers at all -> percentile null; low confidence + flag note
            confidence = "low"
        elif peer_widened:
            # widened to taluka due to small group: nudge confidence down by one step
            confidence = {"high": "medium", "medium": "low"}.get(confidence, confidence)

        # Stage 0 age-band confidence cap (never raises confidence).
        if scene_age_days is not None:
            if 11 <= scene_age_days <= 20:
                confidence = _cap_confidence(confidence, "medium")
            elif 21 <= scene_age_days <= max_scene_age:
                confidence = _cap_confidence(confidence, "low")

        flagged = compute_flag(evidence_stress_index, claim.claimed_loss_pct, peer_percentile)
        review_priority = compute_review_priority(evidence_stress_index, confidence, flagged)

        reason_codes = compute_reason_codes(
            evidence_stress_index=evidence_stress_index,
            claimed_loss_pct=claim.claimed_loss_pct,
            crop_detected=crop_detected,
            cloud_fraction=cloud_fraction,
            ndvi_sar_conflict_flag=conflict,
            rainfall_deficit=rainfall_deficit_flag(rain_ind.stress),
            soil_moisture_low=sm_ind.stress > 0.5,
        )
    if scene_age_days is not None and 21 <= scene_age_days <= max_scene_age:
        reason_codes.append(scene_age_stale_code())
    if peer_group_label:
        peer_note += f"; {peer_group_label}"

    indicators: list[IndicatorOutput] = [ndvi_ind, sar_ind, rain_ind, sm_ind, cp_ind]

    if peer_group_label:
        offline_flags.append(peer_group_label)
    elif settings.ADAPTER_MODE == "live":
        # Peer stresses come from the local claims store, which is SYNTHETIC even in live mode.
        offline_flags.append("peer group: SYNTHETIC / OFFLINE SAMPLE claims store")

    data_quality_note_parts = []
    if no_evidence:
        data_quality_note_parts.append("INSUFFICIENT EVIDENCE: NEEDS HUMAN REVIEW")
    if crop_not_detected:
        data_quality_note_parts.append(CROP_NOT_DETECTED_NOTE)
    if sar_only:
        data_quality_note_parts.append(
            "SAR shown as context only (VV/VH dB, scene, date in SAR indicator); "
            "no SAR baseline, absolute sigma0 not scored; insufficient evidence for scoring; "
            "low confidence"
        )
    if baseline_quality_note:
        data_quality_note_parts.append(baseline_quality_note)
    if cloud_fraction > settings.CLOUD_THRESHOLD:
        data_quality_note_parts.append("cloud cover too high, low confidence")
    if conflict:
        data_quality_note_parts.append("NDVI/SAR conflict, low confidence")
    if peer_widened and peer_group:
        data_quality_note_parts.append("peer group below min size; widened to taluka")
    elif peer_widened and not peer_group:
        data_quality_note_parts.append("no valid peers; peer percentile n/a, low confidence")
    if scene_age_days is not None and scene_age_days > max_scene_age:
        data_quality_note_parts.append(
            f"NDVI scene is {scene_age_days} days old (over {max_scene_age} days): context only, never scored"
        )
    if offline_flags:
        data_quality_note_parts.append("; ".join(sorted(set(offline_flags))))
    data_quality_note = "; ".join(data_quality_note_parts) or None

    return ClaimOutput(
        claim_id=claim.claim_id,
        evidence_stress_index=evidence_stress_index,
        evidence_status=("INSUFFICIENT EVIDENCE: NEEDS HUMAN REVIEW" if no_evidence else None),
        confidence=confidence,
        review_priority=review_priority,
        peer_percentile=peer_percentile,
        queue="NO_EVIDENCE" if no_evidence else "SCORED",
        no_evidence_reason=no_evidence_reason,
        ndvi_scene_age_days=scene_age_days,
        ndvi_scene_age_band=scene_age_band,
        reason_codes=reason_codes,
        indicators=indicators,
        data_quality_note=data_quality_note,
        flagged=flagged,
    )


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@app.get("/health", response_model=HealthResponse)
def health():
    return HealthResponse(status="ok", mode="offline-capable")


@app.post("/score", response_model=ClaimOutput)
def score(claim: ClaimInput):
    """Score a single claim. Never returns approve/reject — only flags for review.

    Errors are handled by the app-level generic handlers (no claim details).
    """
    return score_claim(claim)


@app.post("/score/batch", response_model=BatchScoreResponse)
def score_batch(batch: BatchScoreRequest):
    """Score many claims. Returns claim_id-level results only (no geometry, no approve/reject)."""
    results = [score_claim(claim) for claim in batch.claims]
    return BatchScoreResponse(count=len(results), results=results)


@app.post("/validate", response_model=ValidationSummary)
def validate(req: ValidateRequest):
    """Score claims, then compare flags with field re-checks.

    Returns aggregate agreement / precision / recall only — no claim-level
    details. Re-check rows whose claim_id is not in the posted claims are ignored.
    """
    results = [score_claim(claim) for claim in req.claims]
    flags = {r.claim_id: r.flagged for r in results}
    claimed = {c.claim_id: c.claimed_loss_pct for c in req.claims}
    crop_absent = {}
    for claim, res in zip(req.claims, results):
        cp = next((i for i in res.indicators if i.name == "crop_presence"), None)
        crop_absent[claim.claim_id] = bool(cp is not None and not cp.provenance.get("crop_detected", False))
    records = [
        RecheckRecord(
            claim_id=row.claim_id,
            field_loss_pct=row.field_loss_pct,
            field_finding=row.field_finding,
            notes=row.notes,
        )
        for row in req.recheck
        if row.claim_id in flags
    ]
    summary = validation_summary(
        flags,
        records,
        claimed,
        crop_absent,
        gap_threshold=float(settings.GAP_THRESHOLD),
    )
    return ValidationSummary(**summary)


# ---------------------------------------------------------------------------
# Static dashboard (local assets) + local claims file for the dashboard only
# ---------------------------------------------------------------------------

_ROOT_DIR = Path(__file__).resolve().parents[2]
_BACKEND_DIR = Path(__file__).resolve().parents[1]
_DASHBOARD_DIR = _ROOT_DIR / "dashboard"

if _DASHBOARD_DIR.is_dir():
    app.mount("/dashboard", StaticFiles(directory=str(_DASHBOARD_DIR), html=True), name="dashboard")


# Allowlist: /local-data/ serves ONLY these known local files. No directory
# listing and no user-controlled path segments are used.
_LOCAL_DATA_ALLOWLIST: dict[str, tuple[str, str]] = {
    "SYNTHETIC_claims.geojson": ("SYNTHETIC_claims.geojson", "application/geo+json"),
    "SYNTHETIC_claims.csv": ("SYNTHETIC_claims.csv", "text/csv"),
}


@app.get("/local-data/{filename}", include_in_schema=False)
def local_data_file(filename: str):
    """Serve only allowlisted local SYNTHETIC claims files to the dashboard.

    Geometry is read by the dashboard from the local file only; no scoring
    response ever includes geometry. LOCAL-ONLY: server binds to 127.0.0.1.
    Anything not on the allowlist (including path-traversal attempts) -> 404.
    """
    entry = _LOCAL_DATA_ALLOWLIST.get(filename)
    if entry is None:
        raise HTTPException(status_code=404, detail="Not found")
    data_dir = (_BACKEND_DIR / "data").resolve()
    path = (data_dir / entry[0]).resolve()
    if path.parent != data_dir or not path.is_file():
        raise HTTPException(status_code=404, detail="Not found")
    return FileResponse(path, media_type=entry[1])


@app.get("/crop-calendar")
def crop_calendar():
    """Return the crop-calendar config table."""
    from app.indicators import CROP_CALENDAR

    return CROP_CALENDAR


@app.get("/config")
def config():
    """Return pilot-tuned thresholds. Marked as pilot-tuned defaults."""
    return {
        "CLOUD_THRESHOLD": settings.CLOUD_THRESHOLD,
        "PEER_FLAG_PERCENTILE": settings.PEER_FLAG_PERCENTILE,
        "GAP_THRESHOLD": settings.GAP_THRESHOLD,
        "PEER_GROUP_MIN_SIZE": settings.PEER_GROUP_MIN_SIZE,
        "CHIRPS_NORMAL_START_YEAR": settings.CHIRPS_NORMAL_START_YEAR,
        "CHIRPS_NORMAL_END_YEAR": settings.CHIRPS_NORMAL_END_YEAR,
        "CHIRPS_NORMAL_MIN_YEARS": settings.CHIRPS_NORMAL_MIN_YEARS,
        "CHIRPS_NORMAL_FLOOR_MM": settings.CHIRPS_NORMAL_FLOOR_MM,
        "NDVI_MIN_CLEAR_FRACTION": settings.NDVI_MIN_CLEAR_FRACTION,
        "CROP_PRESENCE_MIN_NDVI": settings.CROP_PRESENCE_MIN_NDVI,
        "CROP_PRESENCE_MIN_NDVI_SOURCE": "pilot default (not calibrated)",
        "RAINFALL_MIN_WINDOW_DAYS": settings.RAINFALL_MIN_WINDOW_DAYS,
        "S2_CLAIM_LOOKBACK_DAYS": settings.S2_CLAIM_LOOKBACK_DAYS,
        "S2_SCENE_MAX_AGE_DAYS": settings.S2_SCENE_MAX_AGE_DAYS,
        "S2_SCENE_PICKER": settings.S2_SCENE_PICKER,
        "S2_MAX_CANDIDATE_SCENES": settings.S2_MAX_CANDIDATE_SCENES,
        "S2_BASELINE_DOY_HALF_WINDOW_DAYS": settings.S2_BASELINE_DOY_HALF_WINDOW_DAYS,
        "S2_BASELINE_MIN_DOY_YEARS": settings.S2_BASELINE_MIN_DOY_YEARS,
        "S1_CLAIM_LOOKBACK_DAYS": settings.S1_CLAIM_LOOKBACK_DAYS,
        "S1_SPECKLE_WINDOW": settings.S1_SPECKLE_WINDOW,
        "S1_NESZ_DB": settings.S1_NESZ_DB,
        "S1_NOISE_FLOOR_MARGIN_DB": settings.S1_NOISE_FLOOR_MARGIN_DB,
        "S1_NOISE_FLOOR_MARGIN_SOURCE": "pilot default (not an ESA figure)",
        "RAINFALL_BREAKPOINTS": settings.RAINFALL_BREAKPOINTS,
        "SOIL_MOISTURE_BREAKPOINTS": settings.SOIL_MOISTURE_BREAKPOINTS,
        "note": "pilot-tuned defaults; tune in pilot",
    }
