"""Per-indicator computation.

Each indicator returns a dict with: value, stress (0-1), baseline, anomaly,
quality (good/marginal/poor), provenance, data_quality_note.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

import numpy as np

from app.deps import settings
from app.schema import IndicatorOutput


def _stress_from_anomaly(anomaly: float, breakpoints: list[float], direction: str = "negative") -> float:
    """Normalise anomaly to 0-1 stress. Negative anomaly (worse than baseline) = stress.

    direction='negative': stress increases as anomaly goes more negative.
    breakpoints: [mild, moderate, severe] anomaly thresholds (negative values).
    """
    if direction == "negative":
        if anomaly >= 0:
            return 0.0
        a = abs(anomaly)
        b0, b1, b2 = (breakpoints + [0.5, 1.0])[:3]
        if a >= b2:
            return 1.0
        if a >= b1:
            return 0.5 + 0.5 * min(1.0, (a - b1) / max(b2 - b1, 1e-6))
        if a >= b0:
            return 0.2 + 0.3 * min(1.0, (a - b0) / max(b1 - b0, 1e-6))
        return 0.2 * min(1.0, a / max(b0, 1e-6))
    else:  # "positive" — stress increases as anomaly goes more positive
        if anomaly <= 0:
            return 0.0
        a = anomaly
        b0, b1, b2 = (breakpoints + [0.5, 1.0])[:3]
        if a >= b2:
            return 1.0
        if a >= b1:
            return 0.5 + 0.5 * min(1.0, (a - b1) / max(b2 - b1, 1e-6))
        if a >= b0:
            return 0.2 + 0.3 * min(1.0, (a - b0) / max(b1 - b0, 1e-6))
        return 0.2 * min(1.0, a / max(b0, 1e-6))


def _breakpoints(crop: str, season: str) -> list[float]:
    import json

    try:
        table = json.loads(settings.STRESS_BREAKPOINTS_JSON)
    except Exception:
        table = {}
    return table.get(crop, {}).get(season, [0.1, 0.3, 0.5])


# ---------------------------------------------------------------------------
# I1 — NDVI anomaly vs baseline (Sentinel-2)
# ---------------------------------------------------------------------------


def compute_ndvi_anomaly(
    claim: dict,
    ndvi_season: float,
    ndvi_baseline: float,
    cloud_fraction: float,
    baseline_spread: float | None = None,
    clear_fraction: float | None = None,
) -> IndicatorOutput:
    prov: dict[str, Any] = {"source": "Sentinel-2 L2A", "adapter": "sentinel2", "band": "NDVI + SCL"}
    if clear_fraction is None:
        clear_fraction = 1.0 - float(cloud_fraction)
    clear_fraction = max(0.0, min(1.0, float(clear_fraction)))
    min_clear = float(settings.NDVI_MIN_CLEAR_FRACTION)
    prov["clear_fraction"] = round(clear_fraction, 4)
    prov["min_clear_fraction"] = min_clear
    # Cloud validity: NDVI from a plot with fewer clear pixels than the minimum
    # is INVALID. It gets no anomaly and no stress. SAR has no baseline and is
    # shown as context only, never as a replacement stress. CROP_NOT_DETECTED
    # is suppressed by the caller (crop presence is not checked when NDVI is
    # invalid).
    if clear_fraction < min_clear:
        bps = _breakpoints(claim["crop"], claim["season"])
        prov["ndvi_valid"] = False
        prov["ndvi_rejected_value"] = round(float(ndvi_season), 4)
        prov["fallback"] = "SAR"
        return IndicatorOutput(
            name="ndvi_anomaly",
            type="outcome",
            stress=0.0,
            value=None,
            baseline=ndvi_baseline,
            anomaly=None,
            quality="poor",
            provenance=prov,
            note=(
                f"NDVI INVALID: clear pixel fraction {clear_fraction:.3f} is below the "
                f"minimum {min_clear:.2f}; no anomaly computed; SAR shown as context only (no SAR baseline)"
            ),
        )
    prov["ndvi_valid"] = True
    anomaly = ndvi_season - ndvi_baseline
    bps = _breakpoints(claim["crop"], claim["season"])
    stress = _stress_from_anomaly(anomaly, bps, direction="negative")
    quality = "poor" if cloud_fraction > settings.CLOUD_THRESHOLD else ("marginal" if cloud_fraction > 0.2 else "good")
    note = f"cloud_fraction={cloud_fraction:.3f}; clear_fraction={clear_fraction:.3f}"
    # A real baseline carries its own interannual spread (SD of the retained year
    # medians). A negative anomaly smaller than that spread is inside normal year
    # to year variation and must NOT count as loss evidence (stress = 0).
    if baseline_spread is not None:
        try:
            spread = max(0.0, float(baseline_spread))
        except (TypeError, ValueError):
            spread = 0.0
        prov["baseline_spread"] = round(spread, 4)
        if anomaly < 0 and abs(anomaly) <= spread:
            stress = 0.0
            prov["anomaly_within_spread"] = True
            note += (
                f"; anomaly {anomaly:+.3f} is within the baseline interannual spread "
                f"({spread:.3f}) — not counted as loss evidence"
            )
        else:
            prov["anomaly_within_spread"] = False
    if cloud_fraction > settings.CLOUD_THRESHOLD:
        note += "; CLOUD_HIGH — low confidence; SAR context only (no SAR baseline)"
    return IndicatorOutput(
        name="ndvi_anomaly",
        type="outcome",
        stress=stress,
        value=ndvi_season,
        baseline=ndvi_baseline,
        anomaly=anomaly,
        quality=quality,
        provenance=prov,
        note=note,
    )


# ---------------------------------------------------------------------------
# I2 — SAR backscatter (Sentinel-1) — context only (no SAR baseline yet)
# ---------------------------------------------------------------------------


def compute_sar_change(
    claim: dict,
    sar_change_db: float | None,
) -> IndicatorOutput:
    """SAR backscatter — context only until a SAR baseline exists.

    Absolute sigma0 is not a change and must not produce an outcome stress
    value. SAR stays visible as context (value in dB, provenance), stress null.
    """
    value = None if sar_change_db is None else float(sar_change_db)
    return IndicatorOutput(
        name="sar_change",
        type="context",
        stress=None,
        value=value,
        baseline=None,
        anomaly=None,
        quality="marginal",
        provenance={"source": "Sentinel-1 GRD", "adapter": "sentinel1", "polarisation": "VV"},
        note="SAR context only: no SAR baseline; absolute sigma0 is not scored",
    )


# ---------------------------------------------------------------------------
# I3 — Rainfall deficit vs normal (CHIRPS v3) — context/cause only
# ---------------------------------------------------------------------------


def compute_rainfall_deficit(
    claim: dict,
    rain_season: float | None,
    rain_normal: float | None,
    window_days: int | None = None,
) -> IndicatorOutput:
    """I3 — rainfall deficit vs CHIRPS's own climatology (context/cause only).

    Window: the claim season-to-date window, never a single day. Minimum window
    length = RAINFALL_MIN_WINDOW_DAYS (default 30 days, six CHIRPS pentads). A
    shorter window gives no anomaly and no deficit code.

    The anomaly is RELATIVE to the CHIRPS v3 normal:
        anomaly = (rain_season - rain_normal) / rain_normal
    A positive normal below CHIRPS_NORMAL_FLOOR_MM (default 10 mm) gives NO
    anomaly and NO deficit code (stress 0, quality poor): tiny dry-season
    normals cannot produce percentage anomalies or a deficit code.
    Absolute mm are not comparable across rainfall products (CHIRPS, ERA5,
    MERRA-2), so CHIRPS mm are never compared with another product's mm.
    If the CHIRPS normal is missing or zero, no anomaly is computed
    (stress 0, quality poor, anomaly None). Surplus -> stress 0.
    RAINFALL_DEFICIT is emitted iff stress > 0 (see scoring.rainfall_deficit_flag).
    """
    floor = max(0.0, float(settings.CHIRPS_NORMAL_FLOOR_MM))
    min_days = max(1, int(settings.RAINFALL_MIN_WINDOW_DAYS))
    base_prov = {
        "source": "CHIRPS v3",
        "adapter": "chirps",
        "resolution_deg": 0.05,
        "anomaly_unit": "fraction of normal",
        "normal_floor_mm": floor,
        "window_days": window_days,
        "min_window_days": min_days,
    }
    if window_days is not None and int(window_days) < min_days:
        return IndicatorOutput(
            name="rainfall_deficit",
            type="context",
            stress=0.0,
            value=rain_season,
            baseline=rain_normal,
            anomaly=None,
            quality="poor",
            provenance={**base_prov, "window_ok": False},
            note=(
                f"rainfall window {int(window_days)} day(s) is below the minimum "
                f"{min_days} days; deficit not computed (never a single day); "
                "context/cause only; not used in evidence_stress_index"
            ),
        )
    if rain_season is None or rain_normal is None or not np.isfinite(rain_normal) or rain_normal <= 0:
        return IndicatorOutput(
            name="rainfall_deficit",
            type="context",
            stress=0.0,
            value=rain_season,
            baseline=rain_normal if (rain_normal is not None and np.isfinite(rain_normal)) else None,
            anomaly=None,
            quality="poor",
            provenance={**base_prov, "window_ok": True, "normal_source": "CHIRPS v3 climatology (unavailable)"},
            note=(
                "CHIRPS climatology normal unavailable or zero; anomaly not computed "
                "(never treated as a deficit); context/cause only; not used in evidence_stress_index"
            ),
        )
    normal = float(rain_normal)
    if floor > 0 and normal < floor:
        return IndicatorOutput(
            name="rainfall_deficit",
            type="context",
            stress=0.0,
            value=float(rain_season),
            baseline=normal,
            anomaly=None,
            quality="poor",
            provenance={
                **base_prov,
                "window_ok": True,
                "normal_source": "CHIRPS v3 climatology",
                "normal_below_floor": True,
            },
            note=(
                f"CHIRPS normal {normal:.3f} mm is below the {floor:g} mm floor; "
                "no anomaly and no deficit computed; "
                "context/cause only; not used in evidence_stress_index"
            ),
        )
    anomaly = (float(rain_season) - normal) / normal
    # stress from deficit only; surplus -> stress 0 (breakpoints from config)
    stress = _stress_from_anomaly(anomaly, settings.RAINFALL_BREAKPOINTS, direction="negative")
    note = (
        "anomaly = (season - normal) / normal vs CHIRPS v3 climatology; "
        "absolute mm are not comparable across rainfall products; "
        "context/cause only; not used in evidence_stress_index"
    )
    return IndicatorOutput(
        name="rainfall_deficit",
        type="context",
        stress=stress,
        value=float(rain_season),
        baseline=normal,
        anomaly=anomaly,
        quality="good",
        provenance={
            **base_prov,
            "window_ok": True,
            "normal_source": "CHIRPS v3 climatology",
            "normal_below_floor": False,
        },
        note=note,
    )


# ---------------------------------------------------------------------------
# I4 — Soil-moisture anomaly (NISAR L4, fallback ERA5-Land) — context/cause only
# ---------------------------------------------------------------------------


def compute_soil_moisture_anomaly(
    claim: dict,
    sm_season: float,
    sm_baseline: float,
    source: str = "NISAR L4",
) -> IndicatorOutput:
    anomaly = sm_season - sm_baseline
    stress = _stress_from_anomaly(anomaly, settings.SOIL_MOISTURE_BREAKPOINTS, direction="negative")
    note = "context/cause only; not used in evidence_stress_index"
    if source == "ERA5-Land":
        note += "; NISAR unavailable/beta-quality-poor, fell back to ERA5-Land"
    return IndicatorOutput(
        name="soil_moisture_anomaly",
        type="context",
        stress=stress,
        value=sm_season,
        baseline=sm_baseline,
        anomaly=anomaly,
        quality="marginal" if source == "NISAR L4" else "good",
        provenance={"source": source, "adapter": "nisar" if source == "NISAR L4" else "era5", "layer": "0-5 cm"},
        note=note,
    )


# ---------------------------------------------------------------------------
# I5 — Crop-presence check (heuristic with known limits)
# ---------------------------------------------------------------------------

CROP_CALENDAR: dict[str, dict[str, dict[str, str]]] = {
    "soybean": {
        "kharif": {"sowing": "mid-Jun – mid-Jul", "harvest": "late-Sep – mid-Oct", "in_season": "sowing → harvest"},
    },
    "cotton": {
        "kharif": {"sowing": "mid-May – mid-Jul", "harvest": "Oct – Dec", "in_season": "sowing → harvest"},
    },
    "wheat": {
        "rabi": {"sowing": "mid-Oct – mid-Dec", "harvest": "Mar – Apr", "in_season": "sowing → harvest"},
    },
    "gram": {
        "rabi": {"sowing": "mid-Oct – mid-Nov", "harvest": "Feb – Mar", "in_season": "sowing → harvest"},
    },
    "sorghum": {
        "kharif": {"sowing": "Jun – Jul", "harvest": "Sep–Oct", "in_season": "sowing → harvest"},
        "rabi": {"sowing": "Oct – Nov", "harvest": "Feb–Mar", "in_season": "sowing → harvest"},
    },
}

# Machine-readable season start (month, day) for the season-to-date rainfall
# window [season start, claim date]. Unknown crop/season falls back to the
# 90 days ending on the claim date.
SEASON_START_MMDD: dict[tuple[str, str], tuple[int, int]] = {
    ("soybean", "kharif"): (6, 15),
    ("cotton", "kharif"): (5, 15),
    ("wheat", "rabi"): (10, 15),
    ("gram", "rabi"): (10, 15),
    ("sorghum", "kharif"): (6, 15),
    ("sorghum", "rabi"): (10, 15),
}


def season_to_date_window(crop: str, season: str, claim_date: date) -> tuple[date, date]:
    """Claim season-to-date window [start, claim_date] (never a single day)."""
    c = str(getattr(crop, "value", crop)).lower()
    s = str(getattr(season, "value", season)).lower()
    mmdd = SEASON_START_MMDD.get((c, s))
    if mmdd is None:
        return claim_date - timedelta(days=89), claim_date
    month, day = mmdd
    year = claim_date.year
    try:
        start = date(year, month, day)
    except ValueError:
        start = date(year, month, min(day, 28))
    if start > claim_date:
        try:
            start = date(year - 1, month, day)
        except ValueError:
            start = date(year - 1, month, min(day, 28))
    return start, claim_date


def in_season_window(crop: str, season: str) -> dict[str, str] | None:
    return CROP_CALENDAR.get(crop, {}).get(season)


def compute_crop_presence(
    claim: dict,
    ndvi_phenology_score: float,
    land_cover_hint: str | None,
    claim_date: date,
    ndvi_valid: bool = True,
) -> IndicatorOutput:
    """Heuristic crop-presence check.

    Known limits: phenology-based detection can miss short-duration crops,
    multi-cropping, and cloud-obscured windows. Treat CROP_NOT_DETECTED as a
    supporting signal, not proof of absence. When NDVI is invalid (clear pixel
    fraction below the minimum), crop presence is NOT checked and
    CROP_NOT_DETECTED is suppressed.
    """
    calendar = in_season_window(claim["crop"], claim["season"])
    in_season = bool(calendar)  # simplified: within configured sowing→harvest window
    if not ndvi_valid:
        return IndicatorOutput(
            name="crop_presence",
            type="context",
            stress=None,
            value=None,
            baseline=None,
            anomaly=None,
            quality="poor",
            provenance={
                "source": "NDVI phenology + land-cover hint",
                "adapter": "croppresence",
                "crop_checked": False,
                "crop_detected": False,
                "note_reason": "NDVI invalid (clear fraction below minimum)",
            },
            note=("not checked: NDVI invalid (too few clear pixels); CROP_NOT_DETECTED suppressed"),
        )
    crop_min = float(settings.CROP_PRESENCE_MIN_NDVI)
    detected = ndvi_phenology_score > crop_min and (land_cover_hint is None or land_cover_hint != "non_crop")
    if not detected:
        # Not stress evidence: low vegetation cannot confirm a crop and the
        # cause is ambiguous. Stress is null; the caller treats the plot as
        # NO_EVIDENCE (no claim-direction code, excluded from the peer pool).
        return IndicatorOutput(
            name="crop_presence",
            type="context",
            stress=None,
            value=ndvi_phenology_score,
            baseline=None,
            anomaly=None,
            quality="marginal",
            provenance={
                "source": "NDVI phenology + land-cover hint",
                "adapter": "croppresence",
                "crop_checked": True,
                "crop_detected": False,
                "ndvi_threshold": crop_min,
                "threshold_source": "pilot default (not calibrated)",
                "note_reason": "vegetation too low to confirm a crop",
            },
            note=(
                "vegetation too low to confirm a crop; cause ambiguous (failed crop, fallow, late sowing, mask error)"
            ),
        )
    note = "heuristic — known limits: may miss short-duration/multi-crop/cloud-obscured plots; supporting signal only"
    if not in_season:
        note += "; claim outside configured in-season window"
    return IndicatorOutput(
        name="crop_presence",
        type="context",
        stress=0.0,
        value=ndvi_phenology_score,
        baseline=None,
        anomaly=None,
        quality="marginal",
        provenance={
            "source": "NDVI phenology + land-cover hint",
            "adapter": "croppresence",
            "crop_checked": True,
            "crop_detected": True,
            "ndvi_threshold": crop_min,
            "threshold_source": "pilot default (not calibrated)",
        },
        note=note,
    )


# ---------------------------------------------------------------------------
# I6 — Peer comparison
# ---------------------------------------------------------------------------


def compute_peer_percentile(
    claim: dict,
    peer_group: list[dict],
    claim_stress: float,
) -> tuple[float | None, bool, str]:
    """Compare claim to peer group (same crop, village, season).

    Formula (per-claim peer percentile, 0-100):

        peer_percentile_c = min(100, max(0, 100 * (L_c + 0.5 * E_c) / N_P))

        L_c = number of peers whose stress_outcome is strictly LOWER than the
              claim's stress outcome (stress here = evidence_stress_index / 100)
        E_c = number of peers whose stress_outcome is EQUAL to the claim's
              stress outcome (mid-rank ties; tied peers count as half lower)
        N_P = size of the peer group (same crop x village x season; widened
              to same crop x taluka x season when N_P < PEER_GROUP_MIN_SIZE)

    Mid-rank rule: a cohort where every peer has the same stress as the claim
    (for example all stress 0) gives (0 + 0.5 * N) / N * 100 = 50, the middle,
    so an all-tie cohort is never in either outlier tail and is not flagged.

    Worked example (pilot defaults, N_P = 10 peers = minimum size, with stress
    outcomes 0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 1.0):
      - claim stress 0.15 -> L_c = 1 (only 0.1 is lower) -> 100 * 1 / 10 = 10.0
        (10.0 <= PEER_FLAG_PERCENTILE 20 -> peer condition holds)
      - claim stress 0.45 -> L_c = 4 -> 100 * 4 / 10 = 40.0
      - claim stress 0.95 -> L_c = 9 -> 100 * 9 / 10 = 90.0
    A low percentile means the claim's evidence stress is LOWER than most
    peers (low-stress tail); a high percentile means it is HIGHER than most
    peers (high-stress tail); 50 is the middle of the peer group. Peer
    percentile is one half of the flag rule: flag = (|evidence_stress_index -
    claimed_loss_pct| >= GAP_THRESHOLD) AND (peer_percentile <=
    PEER_FLAG_PERCENTILE OR peer_percentile >= 100 - PEER_FLAG_PERCENTILE).

    Returns (percentile, widened, confidence_note).
    Minimum peer-group size default 10; below that widen to taluka and lower
    confidence. Point-geometry rule: Point geometry matched by village
    containment (taluka when widened).
    """
    # Peers without an outcome stress (for example SAR-only plots, which have
    # insufficient evidence for scoring) are excluded from the peer pool.
    peer_group = [p for p in peer_group if p.get("stress_outcome") is not None]
    same_village = [
        p
        for p in peer_group
        if p.get("crop") == claim["crop"]
        and p.get("season") == claim["season"]
        and p.get("village") == claim["village"]
    ]
    widened = False
    if len(same_village) < settings.PEER_GROUP_MIN_SIZE:
        same_village = [
            p
            for p in peer_group
            if p.get("crop") == claim["crop"]
            and p.get("season") == claim["season"]
            and p.get("taluka") == claim["taluka"]
        ]
        widened = True

    if not same_village:
        # No valid peers: percentile is null, never a neutral 50. Mid-rank 50
        # is kept only for genuine ties among valid (non-null stress) peers.
        return None, widened, "no valid peers; peer percentile null"

    # Mid-rank percentile: half credit for ties, so an all-tie cohort gives 50.
    peer_stresses = [p.get("stress_outcome", 0.0) for p in same_village]
    lower = sum(1 for s in peer_stresses if s < claim_stress)
    equal = sum(1 for s in peer_stresses if s == claim_stress)
    percentile = ((lower + 0.5 * equal) / len(peer_stresses)) * 100
    percentile = min(100.0, max(0.0, percentile))  # clamp to [0, 100]

    note = f"peer_group_size={len(same_village)}"
    if widened:
        note += "; widened to taluka (below min size); confidence lowered"
    return percentile, widened, note
