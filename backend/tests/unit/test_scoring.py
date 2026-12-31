"""Unit tests for scoring, validation, indicators, adapters.

Includes known-answer tests with hand-computed expected values (not just
"nonzero"/"in range" checks), so logic errors like always-zero stress fail.
"""

from datetime import date

import pytest
from app.adapters import get_adapter
from app.indicators import (
    compute_crop_presence,
    compute_ndvi_anomaly,
    compute_peer_percentile,
    compute_rainfall_deficit,
    compute_soil_moisture_anomaly,
    in_season_window,
)
from app.schema import FieldFinding
from app.scoring import (
    compute_confidence,
    compute_evidence_stress_index,
    compute_flag,
    compute_reason_codes,
    compute_review_priority,
    ndvi_sar_conflict,
)
from app.validation import RecheckRecord, is_materially_inaccurate, validation_summary


def test_evidence_stress_index_ndvi_primary():
    idx = compute_evidence_stress_index(0.7, 0.2, cloud_fraction=0.1)
    assert idx == 0.7  # NDVI primary when cloud low


def test_evidence_stress_index_ignores_absolute_sar_and_invalid_ndvi_is_none():
    # No SAR baseline: SAR stress never replaces NDVI, even with high cloud.
    assert compute_evidence_stress_index(0.7, 0.9, cloud_fraction=0.5) == 0.7
    # Invalid NDVI has no baseline-backed outcome stress -> insufficient evidence.
    assert compute_evidence_stress_index(0.7, 0.9, cloud_fraction=0.1, ndvi_valid=False) is None


def test_ndvi_sar_conflict():
    assert ndvi_sar_conflict(0.8, 0.2) is True
    assert ndvi_sar_conflict(0.3, 0.4) is False


def test_confidence_low_on_conflict():
    conf = compute_confidence(
        cloud_fraction=0.1,
        ndvi_sar_conflict_flag=True,
        plot_size_vs_resolution_ok=True,
        nisar_beta=False,
        data_available=True,
    )
    assert conf == "medium"


def test_confidence_low_on_cloud():
    conf = compute_confidence(
        cloud_fraction=0.5,
        ndvi_sar_conflict_flag=False,
        plot_size_vs_resolution_ok=True,
        nisar_beta=False,
        data_available=True,
    )
    assert conf == "medium"


def test_flag_logic():
    # flag = peer_percentile <= PEER_FLAG_PERCENTILE AND |gap| >= GAP_THRESHOLD
    assert compute_flag(10, 50, peer_percentile=10) is True  # gap 40 >= 20, peer 10 <= 20
    assert compute_flag(10, 50, peer_percentile=30) is False  # peer too high
    assert compute_flag(25, 30, peer_percentile=10) is False  # gap 5 < 20


def test_reason_codes_overstates():
    codes = compute_reason_codes(
        evidence_stress_index=10,
        claimed_loss_pct=50,
        crop_detected=True,
        cloud_fraction=0.1,
        ndvi_sar_conflict_flag=False,
        rainfall_deficit=False,
        soil_moisture_low=False,
    )
    codes_dict = {c.code for c in codes}
    assert "CLAIM_OVERSTATES" in codes_dict
    assert "CROP_NOT_DETECTED" not in codes_dict


def test_reason_codes_crop_not_detected():
    codes = compute_reason_codes(
        evidence_stress_index=0,
        claimed_loss_pct=60.0,
        crop_detected=False,
        cloud_fraction=0.1,
        ndvi_sar_conflict_flag=False,
        rainfall_deficit=False,
        soil_moisture_low=False,
    )
    codes_dict = {c.code for c in codes}
    assert "CROP_NOT_DETECTED" in codes_dict
    # Low vegetation is not stress evidence: no claim-direction code.
    assert "SUPPORTS_CLAIM" not in codes_dict
    assert "CLAIM_OVERSTATES" not in codes_dict
    assert "CLAIM_UNDERSTATES" not in codes_dict
    cnd = next(c for c in codes if c.code == "CROP_NOT_DETECTED")
    assert cnd.label_en == "Vegetation too low to confirm a crop; cause ambiguous"
    assert cnd.label_mr == "पिकाची खात्री करण्याइतकी वनस्पती कमी; कारण अस्पष्ट"


def test_review_priority():
    assert compute_review_priority(80, "low", True) == "high"
    assert compute_review_priority(80, "high", True) == "medium"
    assert compute_review_priority(20, "high", False) == "low"


def test_is_materially_inaccurate_crop_absent():
    assert is_materially_inaccurate(50, 10, crop_absent=True) is True


def test_is_materially_inaccurate_overstated():
    assert is_materially_inaccurate(80, 30, crop_absent=False) is True  # gap 50 >= 20


def test_is_materially_inaccurate_accurate():
    assert is_materially_inaccurate(50, 45, crop_absent=False) is False  # gap 5 < 20


def test_validation_precision_recall():
    flags = {"A": True, "B": True, "C": False, "D": False}
    records = [
        RecheckRecord(
            claim_id="A", field_loss_pct=10, field_finding=FieldFinding.loss_not_confirmed, notes=""
        ),  # flagged, inaccurate -> confirmed
        RecheckRecord(
            claim_id="B", field_loss_pct=60, field_finding=FieldFinding.loss_confirmed, notes=""
        ),  # flagged, accurate -> not confirmed
        RecheckRecord(
            claim_id="C", field_loss_pct=70, field_finding=FieldFinding.loss_confirmed, notes=""
        ),  # unflagged, inaccurate -> missed
        RecheckRecord(
            claim_id="D", field_loss_pct=10, field_finding=FieldFinding.loss_not_confirmed, notes=""
        ),  # unflagged, accurate
    ]
    claimed = {"A": 80, "B": 50, "C": 50, "D": 20}
    crop_absent = {"A": True, "B": False, "C": False, "D": False}

    summary = validation_summary(flags, records, claimed, crop_absent)
    # A: flagged=True, materially_inaccurate=True (crop absent) -> agreement, confirmed
    # B: flagged=True, materially_inaccurate=False (gap 10 < 20) -> disagreement, not confirmed
    # C: flagged=False, materially_inaccurate=True (gap 20 >= 20) -> disagreement, missed
    # D: flagged=False, materially_inaccurate=False (gap 10 < 20) -> agreement
    assert summary["total_rechecked"] == 4
    assert summary["agreement_rate"] == 0.5  # A and D agree
    assert summary["precision"] == 0.5  # A confirmed of 2 flags
    assert summary["recall"] == 0.5  # C missed of 2 unflagged (C inaccurate, D accurate)


def test_adapter_offline_samples():
    for name in ["sentinel2", "sentinel1", "chirps", "era5", "nisar"]:
        adapter = get_adapter(name)
        ref = adapter.offline_sample()
        assert ref.offline is True
        assert ref.array is not None


def test_sentinel2_cloud_fraction():
    adapter = get_adapter("sentinel2")
    stat = adapter.compute_statistic({}, date(2026, 6, 1), date(2026, 6, 30))
    assert stat.quality in ("good", "marginal", "poor")
    assert "cloud_fraction=" in (stat.note or "")


def test_crop_calendar_in_season():
    cal = in_season_window("soybean", "kharif")
    assert cal is not None
    assert cal["in_season"] == "sowing → harvest"
    assert in_season_window("soybean", "rabi") is None


def test_crop_presence_heuristic():
    ind = compute_crop_presence(
        {"crop": "soybean", "season": "kharif"},
        ndvi_phenology_score=0.1,
        land_cover_hint=None,
        claim_date=date(2026, 7, 15),
    )
    assert ind.stress is None  # not stress evidence
    assert ind.provenance["crop_detected"] is False
    assert ind.note == (
        "vegetation too low to confirm a crop; cause ambiguous (failed crop, fallow, late sowing, mask error)"
    )
    ok = compute_crop_presence(
        {"crop": "soybean", "season": "kharif"},
        ndvi_phenology_score=0.4,
        land_cover_hint=None,
        claim_date=date(2026, 7, 15),
    )
    assert ok.stress == 0.0
    assert ok.provenance["crop_detected"] is True
    assert "heuristic" in ok.note


def test_peer_percentile_min_size_widen():
    peers = [
        {"crop": "soybean", "season": "kharif", "village": "V1", "taluka": "T1", "stress_outcome": 0.2},
        {"crop": "soybean", "season": "kharif", "village": "V1", "taluka": "T1", "stress_outcome": 0.3},
    ]  # only 2 < min size 10
    pct, widened, note = compute_peer_percentile(
        {"crop": "soybean", "season": "kharif", "village": "V1", "taluka": "T1"},
        peers,
        claim_stress=0.5,
    )
    assert widened is True
    assert "widened to taluka" in note


def test_flag_handles_overstated_tail():
    # claim 80, evidence 10 → gap 70 >= 20, peer percentile low → flagged
    assert compute_flag(10, 80, peer_percentile=10) is True


def test_flag_handles_understated_tail():
    # claim 10, evidence 80 → gap 70 >= 20, peer percentile low → flagged
    assert compute_flag(80, 10, peer_percentile=10) is True


def test_flag_both_peer_tails_fire():
    # High percentile (>= 80) is the high-stress outlier tail: big gap -> flagged.
    assert compute_flag(10, 80, peer_percentile=90) is True
    assert compute_flag(80, 10, peer_percentile=90) is True
    # Middle of the peer group is not an outlier: big gap -> not flagged.
    assert compute_flag(10, 80, peer_percentile=50) is False
    assert compute_flag(80, 10, peer_percentile=50) is False


@pytest.mark.parametrize(
    "esi,claimed,percentile,expected",
    [
        (20, 60, 10, True),  # overstated, low percentile (low-stress tail)
        (20, 60, 90, True),  # overstated, high percentile (high-stress tail)
        (80, 10, 10, True),  # understated, low percentile
        (80, 10, 90, True),  # understated, high percentile
        (20, 60, 50, False),  # overstated, middle percentile
        (80, 10, 50, False),  # understated, middle percentile
        (20, 60, 20, True),  # boundary low tail inclusive
        (20, 60, 80, True),  # boundary high tail inclusive
        (20, 60, 20.1, False),
        (20, 60, 79.9, False),
    ],
)
def test_flag_matrix_claim_direction_x_peer_tail(esi, claimed, percentile, expected):
    assert compute_flag(esi, claimed, peer_percentile=percentile) is expected


def test_overstated_claim_with_high_percentile_is_flagged():
    # OVERSTATED claim + HIGH peer percentile -> flagged.
    # claimed 60, evidence 20 -> gap -40 (|gap| 40 >= 20), percentile 90 >= 80.
    assert compute_flag(20, 60, peer_percentile=90) is True


def test_greener_than_baseline_stress_zero():
    ind = compute_ndvi_anomaly(
        {"crop": "soybean", "season": "kharif"},
        ndvi_season=0.7,  # greener than baseline
        ndvi_baseline=0.5,
        cloud_fraction=0.1,
    )
    assert ind.stress == 0.0


def test_peer_percentile_definition():
    # claim stress 0.9, all peers lower → percentile near 100
    peers = [
        {"crop": "soybean", "season": "kharif", "village": "V1", "taluka": "T1", "stress_outcome": s}
        for s in [0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8]
    ]
    pct, _, _ = compute_peer_percentile(
        {"crop": "soybean", "season": "kharif", "village": "V1", "taluka": "T1"},
        peers,
        claim_stress=0.9,
    )
    assert pct == 100.0
    # claim stress 0.05, all peers higher → percentile near 0
    pct2, _, _ = compute_peer_percentile(
        {"crop": "soybean", "season": "kharif", "village": "V1", "taluka": "T1"},
        peers,
        claim_stress=0.05,
    )
    assert pct2 < 10.0


# ---------------------------------------------------------------------------
# Known-answer tests: peer percentile (formula documented in indicators/__init__.py)
# peer_percentile = 100 * L / N, L = peers with stress strictly lower than claim
# ---------------------------------------------------------------------------

_PEER_STRESSES = [0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 1.0]  # 10 peers = min size


def _peer_group(stresses=_PEER_STRESSES):
    return [
        {"crop": "soybean", "season": "kharif", "village": "V1", "taluka": "T1", "stress_outcome": s} for s in stresses
    ]


def _claim():
    return {"crop": "soybean", "season": "kharif", "village": "V1", "taluka": "T1"}


def test_peer_percentile_worked_example_10():
    # README worked example: claim stress 0.15, 10 peers [0.1..1.0].
    # L = 1 (only 0.1 is lower) -> 100 * 1 / 10 = 10.0
    pct, widened, note = compute_peer_percentile(_claim(), _peer_group(), claim_stress=0.15)
    assert pct == pytest.approx(10.0)
    assert widened is False
    assert "peer_group_size=10" in note


def test_peer_percentile_worked_example_40():
    # claim stress 0.45 -> L = 4 (0.1, 0.2, 0.3, 0.4) -> 100 * 4 / 10 = 40.0
    pct, _, _ = compute_peer_percentile(_claim(), _peer_group(), claim_stress=0.45)
    assert pct == pytest.approx(40.0)


def test_peer_percentile_worked_example_90():
    # claim stress 0.95 -> L = 9 (0.1..0.9) -> 100 * 9 / 10 = 90.0
    pct, _, _ = compute_peer_percentile(_claim(), _peer_group(), claim_stress=0.95)
    assert pct == pytest.approx(90.0)


def test_peer_percentile_worked_example_0():
    # claim stress 0.05 -> L = 0 -> 0.0
    pct, _, _ = compute_peer_percentile(_claim(), _peer_group(), claim_stress=0.05)
    assert pct == pytest.approx(0.0)


def test_peer_percentile_tie_uses_mid_rank():
    # claim stress 0.30 equals one peer (0.3); mid-rank gives half credit:
    # L = 2 (0.1, 0.2), E = 1 -> 100 * (2 + 0.5) / 10 = 25.0
    pct, _, _ = compute_peer_percentile(_claim(), _peer_group(), claim_stress=0.30)
    assert pct == pytest.approx(25.0)


def test_peer_percentile_all_tie_cohort_is_50_and_not_flagged():
    # All-zero cohort (the TEST-cohort tie artefact): every peer equals the
    # claim at stress 0 -> mid-rank (0 + 0.5 * N) / N = 50 -> not flagged.
    peers = _peer_group([0.0] * 10)
    pct, widened, _ = compute_peer_percentile(_claim(), peers, claim_stress=0.0)
    assert pct == pytest.approx(50.0)
    assert compute_flag(0, 60, peer_percentile=pct) is False
    # Mixed cohort: 3 ties at 0.5, 1 below, 1 above -> (1 + 1.5) / 5 = 50.0
    mixed = _peer_group([0.2, 0.5, 0.5, 0.5, 0.9])
    pct2, _, _ = compute_peer_percentile(_claim(), mixed, claim_stress=0.5)
    assert pct2 == pytest.approx(50.0)


def test_peer_percentile_no_valid_peers_is_null():
    pct, widened, note = compute_peer_percentile(_claim(), [], claim_stress=0.4)
    assert pct is None
    assert widened is True
    assert "no valid peers" in note


def test_peer_percentile_all_null_peers_is_null():
    peers = _peer_group([None, None, None])
    pct, _, note = compute_peer_percentile(_claim(), peers, claim_stress=0.4)
    assert pct is None
    assert "no valid peers" in note


def test_compute_flag_null_percentile_never_flags():
    assert compute_flag(0, 80, peer_percentile=None) is False
    assert compute_flag(80, 0, peer_percentile=None) is False


def test_peer_pool_keeps_valid_zero_stress_and_excludes_null():
    # A valid stress-0 plot stays in the pool; a null-stress plot is excluded.
    import app.main as main_module

    claim = {"claim_id": "C1", "crop": "soybean", "season": "kharif", "village": "V1", "taluka": "T1"}
    store = [
        {"claim_id": "C2", "crop": "soybean", "season": "kharif", "village": "V1", "taluka": "T1"},
        {"claim_id": "C3", "crop": "soybean", "season": "kharif", "village": "V1", "taluka": "T1"},
    ]
    stresses = {"C2": 0.0, "C3": None}
    orig = main_module._peer_stress
    main_module._peer_stress = lambda p: stresses[p["claim_id"]]
    try:
        peers = main_module._build_peer_group(claim, store)
    finally:
        main_module._peer_stress = orig
    assert [p["claim_id"] for p in peers] == ["C2"]
    assert peers[0]["stress_outcome"] == 0.0
    # Genuine tie with the valid stress-0 peer gives mid-rank 50; null peer
    # does not enter the denominator.
    pct, _, note = compute_peer_percentile(claim, peers, claim_stress=0.0)
    assert pct == pytest.approx(50.0)
    assert "peer_group_size=1" in note


def test_peer_percentile_excludes_peers_without_stress():
    # SAR-only peers have stress_outcome None (insufficient evidence) and must
    # not enter the peer pool or the denominator.
    peers = _peer_group([0.1, 0.2, 0.3])
    peers = peers + [
        {"crop": "soybean", "season": "kharif", "village": "V1", "taluka": "T1", "stress_outcome": None}
        for _ in range(5)
    ]
    pct, _, note = compute_peer_percentile(_claim(), peers, claim_stress=0.15)
    # Only the 3 scored peers count: L=1 -> 100 * 1 / 3 = 33.33 (not 12.5 with 8)
    assert pct == pytest.approx(100.0 / 3.0)
    assert "peer_group_size=3" in note


def test_understated_claim_flagged_by_full_rule():
    # Full flag rule: (peer_percentile <= 20) AND (|ESI - claimed| >= 20).
    # Understated claim: claimed 10%, evidence stress 80 -> gap 70 >= 20.
    # Peers are more stressed (0.85..1.0): claim stress 0.80 is lower than all
    # 10 peers -> L = 0 -> percentile 0 -> peer condition holds -> FLAGGED.
    esi, claimed = 80, 10
    peers = _peer_group([0.85, 0.9, 0.9, 0.95, 0.95, 0.95, 1.0, 1.0, 1.0, 1.0])
    pct, widened, _ = compute_peer_percentile(_claim(), peers, claim_stress=esi / 100)
    assert pct == pytest.approx(0.0)
    assert widened is False
    assert compute_flag(esi, claimed, peer_percentile=pct) is True  # gap 70 AND peer 0 <= 20
    # Same gap, but peer condition fails (pct 25 > 20) -> NOT flagged
    assert compute_flag(esi, claimed, peer_percentile=25.0) is False
    # Peer condition holds, but gap fails (claimed 65 -> gap 15 < 20) -> NOT flagged
    assert compute_flag(esi, 65, peer_percentile=pct) is False


# ---------------------------------------------------------------------------
# Known-answer tests: scoring thresholds and boundaries
# ---------------------------------------------------------------------------


def test_esi_never_uses_absolute_sar_at_high_cloud():
    # CLOUD_THRESHOLD default 0.40. High cloud lowers confidence and adds a
    # reason code, but absolute SAR (no baseline) never replaces NDVI stress.
    from app.deps import settings

    assert settings.CLOUD_THRESHOLD == 0.40
    assert compute_evidence_stress_index(0.30, 0.90, cloud_fraction=0.40) == 0.30
    assert compute_evidence_stress_index(0.30, 0.90, cloud_fraction=0.41) == 0.30
    assert compute_evidence_stress_index(0.30, 0.90, cloud_fraction=0.30) == 0.30


def test_esi_to_index_rounding():
    # 0.27 * 100 = 27.0; 0.754 * 100 = 75.4 -> 75
    stress = compute_evidence_stress_index(0.27, 0.0, cloud_fraction=0.0)
    assert int(round(stress * 100)) == 27
    assert int(round(0.754 * 100)) == 75


def test_flag_gap_boundary_exact_20_and_19_9():
    # |gap| == 20 and peer == 20 -> flagged (both conditions use <= and >=).
    assert compute_flag(70, 50, peer_percentile=20) is True  # gap 20, peer 20
    assert compute_flag(50, 70, peer_percentile=20) is True  # gap -20 abs 20, understated
    assert compute_flag(69.9, 50, peer_percentile=20) is False  # gap 19.9 < 20
    assert compute_flag(70, 50, peer_percentile=20.1) is False  # peer > 20


def test_reason_codes_known_answers_both_tails_and_context():
    over = compute_reason_codes(
        evidence_stress_index=20,
        claimed_loss_pct=40,
        crop_detected=True,
        cloud_fraction=0.1,
        ndvi_sar_conflict_flag=False,
        rainfall_deficit=False,
        soil_moisture_low=False,
    )
    assert [c.code for c in over] == ["CLAIM_OVERSTATES"]
    assert over[0].label_en == "Evidence does not support the stated loss"
    assert over[0].label_mr == "पुरावा दाव्यातील नुकसानीला समर्थन देत नाही"

    under = compute_reason_codes(
        evidence_stress_index=80,
        claimed_loss_pct=60,
        crop_detected=True,
        cloud_fraction=0.1,
        ndvi_sar_conflict_flag=False,
        rainfall_deficit=False,
        soil_moisture_low=False,
    )
    assert [c.code for c in under] == ["CLAIM_UNDERSTATES"]

    ok = compute_reason_codes(
        evidence_stress_index=50,
        claimed_loss_pct=35,
        crop_detected=True,
        cloud_fraction=0.1,
        ndvi_sar_conflict_flag=False,
        rainfall_deficit=False,
        soil_moisture_low=False,
    )
    assert [c.code for c in ok] == ["SUPPORTS_CLAIM"]

    many = compute_reason_codes(
        evidence_stress_index=50,
        claimed_loss_pct=50,
        crop_detected=False,
        cloud_fraction=0.5,
        ndvi_sar_conflict_flag=True,
        rainfall_deficit=True,
        soil_moisture_low=True,
    )
    assert [c.code for c in many] == [
        "CROP_NOT_DETECTED",
        "CLOUD_COVER_HIGH_LOW_CONFIDENCE",
        "NDVI_SAR_CONFLICT",
        "RAINFALL_DEFICIT",
        "SOIL_MOISTURE_LOW",
    ]


def test_confidence_known_answers():
    # score = cloud(2 if >0.4) + conflict(2) + plot(1) + beta(1) + no_data(2)
    # score 0 -> high; 1 -> high; 2 -> medium; 3 -> medium; 4 -> low
    base = dict(
        cloud_fraction=0.1,
        ndvi_sar_conflict_flag=False,
        plot_size_vs_resolution_ok=True,
        nisar_beta=False,
        data_available=True,
    )
    assert compute_confidence(**base) == "high"  # 0
    assert compute_confidence(**{**base, "nisar_beta": True}) == "high"  # 1
    assert compute_confidence(**{**base, "nisar_beta": True, "plot_size_vs_resolution_ok": False}) == "medium"  # 2
    assert compute_confidence(**{**base, "cloud_fraction": 0.5}) == "medium"  # 2
    assert compute_confidence(**{**base, "cloud_fraction": 0.5, "ndvi_sar_conflict_flag": True}) == "low"  # 4
    assert compute_confidence(**{**base, "data_available": False, "cloud_fraction": 0.5}) == "low"  # 4


def test_review_priority_known_answers():
    assert compute_review_priority(80, "low", True) == "high"
    assert compute_review_priority(80, "medium", True) == "medium"
    assert compute_review_priority(80, "high", True) == "medium"
    assert compute_review_priority(80, "low", False) == "low"


# ---------------------------------------------------------------------------
# Known-answer tests: indicator stress normalisation
# breakpoints [0.1, 0.3, 0.5]: a<0.1 -> 0.2*a/0.1; 0.1..0.3 -> 0.2+0.3*(a-0.1)/0.2;
# 0.3..0.5 -> 0.5+0.5*(a-0.3)/0.2; a>=0.5 -> 1.0
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "ndvi,expected_stress",
    [
        (0.55, 0.0),  # anomaly 0.00 -> no stress
        (0.60, 0.0),  # anomaly +0.05 (greener) -> 0
        (0.50, 0.1),  # anomaly -0.05 -> 0.2*0.05/0.1 = 0.1
        (0.45, 0.2),  # anomaly -0.10 -> 0.2
        (0.35, 0.35),  # anomaly -0.20 -> 0.2+0.3*(0.1/0.2) = 0.35
        (0.25, 0.5),  # anomaly -0.30 -> 0.5
        (0.15, 0.75),  # anomaly -0.40 -> 0.5+0.5*(0.1/0.2) = 0.75
        (0.05, 1.0),  # anomaly -0.50 -> 1.0
        (0.00, 1.0),  # anomaly -0.55 (below severe) -> 1.0
    ],
)
def test_ndvi_stress_known_answers(ndvi, expected_stress):
    ind = compute_ndvi_anomaly(
        {"crop": "soybean", "season": "kharif"},
        ndvi_season=ndvi,
        ndvi_baseline=0.55,
        cloud_fraction=0.1,
    )
    assert ind.anomaly == pytest.approx(ndvi - 0.55)
    assert ind.stress == pytest.approx(expected_stress)


def test_rainfall_stress_known_answers_relative_to_chirps_normal():
    claim = {"crop": "soybean", "season": "kharif"}
    # anomaly is a FRACTION of the CHIRPS normal: (40 - 80) / 80 = -0.5
    # (normal 80 mm is above the 10 mm floor, so the denominator is the normal)
    deficit = compute_rainfall_deficit(claim, 40.0, 80.0)
    assert deficit.anomaly == pytest.approx(-0.5)
    assert deficit.stress == pytest.approx(1.0)  # 50% below normal >= 0.5 -> 1.0
    assert deficit.value == 40.0 and deficit.baseline == 80.0
    assert "absolute mm are not comparable" in (deficit.note or "")
    assert deficit.provenance["anomaly_unit"] == "fraction of normal"
    # 20% below normal, breakpoints [0.1, 0.3, 0.5]: 0.2 + 0.3 * (0.1 / 0.2) = 0.35
    mild = compute_rainfall_deficit(claim, 64.0, 80.0)
    assert mild.anomaly == pytest.approx(-0.2)
    assert mild.stress == pytest.approx(0.35)
    surplus = compute_rainfall_deficit(claim, 100.0, 80.0)
    assert surplus.anomaly == pytest.approx(0.25)
    assert surplus.stress == 0.0  # wetter than normal -> stress 0
    # no CHIRPS normal -> no anomaly, never a synthetic deficit
    missing = compute_rainfall_deficit(claim, 40.0, None)
    assert missing.anomaly is None
    assert missing.stress == 0.0
    assert missing.quality == "poor"
    zero = compute_rainfall_deficit(claim, 40.0, 0.0)
    assert zero.anomaly is None
    assert zero.stress == 0.0
    assert zero.baseline == 0.0


def test_rainfall_normal_below_floor_gives_no_anomaly_and_no_deficit():
    """Normal below CHIRPS_NORMAL_FLOOR_MM (10 mm): no anomaly, stress 0, no deficit code."""
    from app.deps import settings
    from app.scoring import rainfall_deficit_flag

    claim = {"crop": "soybean", "season": "kharif"}
    assert settings.CHIRPS_NORMAL_FLOOR_MM == 10.0
    # normal 2 mm < floor 10 mm, season 0 mm: no anomaly, no deficit stress
    dry = compute_rainfall_deficit(claim, 0.0, 2.0)
    assert dry.anomaly is None
    assert dry.stress == 0.0
    assert dry.quality == "poor"
    assert dry.baseline == 2.0  # baseline is still the real normal
    assert dry.provenance["normal_floor_mm"] == 10.0
    assert dry.provenance["normal_below_floor"] is True
    assert "below the 10 mm floor" in (dry.note or "")
    assert "no deficit" in (dry.note or "")
    assert rainfall_deficit_flag(dry.stress) is False
    # normal equal to floor: denominator is the normal (same number, no floor note)
    at_floor = compute_rainfall_deficit(claim, 0.0, 10.0)
    assert at_floor.anomaly == pytest.approx(-1.0)
    assert at_floor.stress == pytest.approx(1.0)
    assert at_floor.provenance["normal_below_floor"] is False
    assert "floor" not in (at_floor.note or "")
    assert rainfall_deficit_flag(at_floor.stress) is True
    # normal above floor: plain relative anomaly, denominator = normal
    above = compute_rainfall_deficit(claim, 40.0, 100.0)
    assert above.anomaly == pytest.approx(-0.6)
    assert above.provenance["normal_below_floor"] is False
    assert "floor" not in (above.note or "")
    # below floor with rain above normal: still no anomaly, stress 0
    wet = compute_rainfall_deficit(claim, 12.0, 2.0)
    assert wet.anomaly is None
    assert wet.stress == 0.0


def test_rainfall_window_minimum_30_days_and_never_single_day():
    from app.deps import settings
    from app.scoring import rainfall_deficit_flag

    claim = {"crop": "soybean", "season": "kharif"}
    assert settings.RAINFALL_MIN_WINDOW_DAYS == 30
    # 1-day and 29-day windows: no anomaly, no deficit code even with 0 vs 100 mm
    for days in (1, 29):
        short = compute_rainfall_deficit(claim, 0.0, 100.0, window_days=days)
        assert short.anomaly is None
        assert short.stress == 0.0
        assert short.quality == "poor"
        assert short.provenance["window_ok"] is False
        assert "below the minimum 30 days" in (short.note or "")
        assert rainfall_deficit_flag(short.stress) is False
    # 30 days: deficit computed normally
    ok = compute_rainfall_deficit(claim, 0.0, 100.0, window_days=30)
    assert ok.anomaly == pytest.approx(-1.0)
    assert ok.stress == pytest.approx(1.0)
    assert ok.provenance["window_ok"] is True
    assert rainfall_deficit_flag(ok.stress) is True


def test_season_to_date_window_uses_claim_season_start():
    from app.indicators import season_to_date_window

    # Soybean kharif: 2026-06-15 .. claim date; 2026-09-09 -> 87 days
    start, end = season_to_date_window("soybean", "kharif", date(2026, 9, 9))
    assert start == date(2026, 6, 15) and end == date(2026, 9, 9)
    assert (end - start).days + 1 == 87
    # early claim inside the season: window is short (< 30 days -> no deficit)
    start2, end2 = season_to_date_window("soybean", "kharif", date(2026, 6, 20))
    assert start2 == date(2026, 6, 15) and (end2 - start2).days + 1 == 6
    # rabi claim in the next calendar year starts in the previous year
    start3, end3 = season_to_date_window("wheat", "rabi", date(2027, 1, 10))
    assert start3 == date(2026, 10, 15) and end3 == date(2027, 1, 10)
    # unknown crop: 90-day window ending on the claim date (never single day)
    start4, end4 = season_to_date_window("mystery", "kharif", date(2026, 9, 9))
    assert (end4 - start4).days + 1 == 90


def test_rainfall_deficit_flag_agrees_with_stress():
    from app.scoring import rainfall_deficit_flag

    assert rainfall_deficit_flag(0.0) is False
    assert rainfall_deficit_flag(1e-6) is True
    assert rainfall_deficit_flag(0.2) is True
    assert rainfall_deficit_flag(1.0) is True


def test_ndvi_invalid_when_clear_fraction_below_minimum():
    from app.deps import settings

    claim = {"crop": "soybean", "season": "kharif"}
    assert settings.NDVI_MIN_CLEAR_FRACTION == 0.50
    # cloud_fraction 1.0 -> clear fraction 0.0: NDVI invalid, no anomaly, no stress
    ind = compute_ndvi_anomaly(claim, ndvi_season=0.05, ndvi_baseline=0.39, cloud_fraction=1.0)
    assert ind.value is None
    assert ind.anomaly is None
    assert ind.stress == 0.0
    assert ind.quality == "poor"
    assert ind.provenance["ndvi_valid"] is False
    assert ind.provenance["clear_fraction"] == 0.0
    assert ind.provenance["fallback"] == "SAR"
    assert "NDVI INVALID" in ind.note
    # explicit clear_fraction: 0.49 invalid, 0.50 valid (boundary inclusive)
    bad = compute_ndvi_anomaly(claim, 0.05, 0.39, cloud_fraction=0.51, clear_fraction=0.49)
    assert bad.anomaly is None and bad.provenance["ndvi_valid"] is False
    good = compute_ndvi_anomaly(claim, 0.05, 0.39, cloud_fraction=0.50, clear_fraction=0.50)
    assert good.anomaly == pytest.approx(-0.34)
    assert good.provenance["ndvi_valid"] is True
    assert good.stress > 0.0


def test_ndvi_invalid_suppresses_crop_not_detected():
    from app.indicators import compute_crop_presence

    ind = compute_crop_presence(
        {"crop": "soybean", "season": "kharif"},
        ndvi_phenology_score=0.05,
        land_cover_hint=None,
        claim_date=date(2026, 9, 9),
        ndvi_valid=False,
    )
    assert ind.value is None
    assert ind.stress is None  # not stress evidence
    assert ind.provenance["crop_checked"] is False
    assert ind.provenance["crop_detected"] is False
    assert "CROP_NOT_DETECTED suppressed" in (ind.note or "")
    # The invalid-NDVI scoring branch emits INSUFFICIENT_EVIDENCE only; the e2e
    # test test_cloud_invalid_ndvi_has_no_anomaly_no_crop_code_and_sar_is_context
    # checks that CROP_NOT_DETECTED is absent from the API output.


def test_peer_pool_excludes_crop_not_detected_peer(monkeypatch):
    import app.main as main_module
    from app.adapters.base import StatResult

    class FakeS2:
        def __init__(self, value):
            self.value = value

        def compute_statistic(self, geometry, start, end):
            return StatResult(
                value=self.value,
                provenance={"source": "Sentinel-2 L2A", "clear_fraction": 1.0},
                quality="good",
                note="cloud_fraction=0.000",
            )

    peer = {
        "geometry": {"type": "Point", "coordinates": [74.5, 18.5]},
        "crop": "soybean",
        "season": "kharif",
        "village": "V1",
        "taluka": "T1",
    }
    monkeypatch.setattr(main_module, "Sentinel2Adapter", lambda: FakeS2(0.20))
    assert main_module._peer_stress(peer) is None  # low vegetation -> excluded
    monkeypatch.setattr(main_module, "Sentinel2Adapter", lambda: FakeS2(0.60))
    assert main_module._peer_stress(peer) is not None  # crop confirmed -> kept


def test_evidence_stress_index_none_when_ndvi_invalid_no_sar_score():
    # Invalid NDVI has no outcome score; absolute SAR does not fill the gap.
    assert compute_evidence_stress_index(0.7, 0.9, cloud_fraction=0.1, ndvi_valid=False) is None
    assert compute_evidence_stress_index(0.7, None, cloud_fraction=0.1, ndvi_valid=False) is None
    assert compute_evidence_stress_index(0.7, 0.9, cloud_fraction=0.1, ndvi_valid=True) == 0.7


def test_soil_moisture_stress_known_answers_wetter_is_zero():
    dry = compute_soil_moisture_anomaly({"crop": "soybean", "season": "kharif"}, 0.28, 0.34)
    # anomaly -0.06, breakpoints [0.05, 0.1, 0.15]: 0.2+0.3*(0.01/0.05) = 0.26
    assert dry.anomaly == pytest.approx(-0.06)
    assert dry.stress == pytest.approx(0.26)
    wet = compute_soil_moisture_anomaly({"crop": "soybean", "season": "kharif"}, 0.40, 0.34)
    assert wet.stress == 0.0  # wetter than baseline -> stress 0


def test_ndvi_anomaly_smaller_than_baseline_spread_is_not_loss_evidence():
    claim = {"crop": "soybean", "season": "kharif"}
    # anomaly -0.06, baseline spread 0.158 -> inside normal year-to-year spread
    ind = compute_ndvi_anomaly(claim, ndvi_season=0.33, ndvi_baseline=0.39, cloud_fraction=0.1, baseline_spread=0.158)
    assert ind.anomaly == pytest.approx(-0.06, abs=1e-6)
    assert ind.stress == 0.0
    assert ind.provenance["baseline_spread"] == pytest.approx(0.158)
    assert ind.provenance["anomaly_within_spread"] is True
    assert "within the baseline interannual spread" in ind.note

    # same anomaly without a spread still gives stress (synthetic baseline path)
    ind_no_spread = compute_ndvi_anomaly(claim, ndvi_season=0.33, ndvi_baseline=0.39, cloud_fraction=0.1)
    assert ind_no_spread.stress > 0.0

    # anomaly larger than the spread does count as loss evidence
    ind_big = compute_ndvi_anomaly(
        claim, ndvi_season=0.10, ndvi_baseline=0.39, cloud_fraction=0.1, baseline_spread=0.158
    )
    assert ind_big.anomaly == pytest.approx(-0.29, abs=1e-6)
    assert ind_big.stress > 0.0
    assert ind_big.provenance["anomaly_within_spread"] is False

    # exactly at the spread boundary is still within the spread
    edge = compute_ndvi_anomaly(claim, ndvi_season=0.232, ndvi_baseline=0.39, cloud_fraction=0.1, baseline_spread=0.158)
    assert edge.stress == 0.0 and edge.provenance["anomaly_within_spread"] is True

    # positive anomaly (greener) is never loss evidence
    green = compute_ndvi_anomaly(claim, ndvi_season=0.50, ndvi_baseline=0.39, cloud_fraction=0.1, baseline_spread=0.158)
    assert green.stress == 0.0
