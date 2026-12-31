"""Scoring: evidence stress index, confidence, reason codes.

Baseline-backed NDVI is the only outcome stress. Without a SAR baseline,
absolute sigma0 never produces a stress value. Flag = (|gap| >=
GAP_THRESHOLD) AND peer outlier (peer_percentile <= PEER_FLAG_PERCENTILE OR
>= 100 - PEER_FLAG_PERCENTILE). Thresholds are pilot-tuned defaults.
"""

from __future__ import annotations

from app.deps import settings
from app.schema import ReasonCode


def compute_evidence_stress_index(
    stress_ndvi: float,
    stress_sar: float | None = None,
    cloud_fraction: float = 0.0,
    ndvi_valid: bool = True,
) -> float | None:
    """Return baseline-backed NDVI stress; None when NDVI is invalid.

    SAR has no baseline yet, so absolute sigma0 must not produce a stress
    value: ``stress_sar`` and ``cloud_fraction`` are accepted for call
    compatibility but ignored. Invalid NDVI means insufficient evidence for
    scoring, not a SAR score.
    """
    if not ndvi_valid:
        return None
    return stress_ndvi


def rainfall_deficit_flag(stress: float) -> bool:
    """RAINFALL_DEFICIT reason code iff the rainfall stress is above zero.

    Any negative rainfall anomaly gives stress > 0; surplus or a normal below
    the floor gives stress 0 and no deficit code. This keeps the code and the
    stress value in agreement.
    """
    try:
        return float(stress) > 0.0
    except (TypeError, ValueError):
        return False


def ndvi_sar_conflict(stress_ndvi: float, stress_sar: float, threshold: float = 0.4) -> bool:
    """True when NDVI and SAR conflict (one high stress, other low)."""
    return abs(stress_ndvi - stress_sar) > threshold


def compute_confidence(
    cloud_fraction: float,
    ndvi_sar_conflict_flag: bool,
    plot_size_vs_resolution_ok: bool,
    nisar_beta: bool,
    data_available: bool,
) -> str:
    """high | medium | low. Lowered by cloud, NDVI/SAR conflict, beta data, poor coverage."""
    score = 0
    if cloud_fraction > settings.CLOUD_THRESHOLD:
        score += 2
    if ndvi_sar_conflict_flag:
        score += 2
    if not plot_size_vs_resolution_ok:
        score += 1
    if nisar_beta:
        score += 1
    if not data_available:
        score += 2
    if score >= 4:
        return "low"
    if score >= 2:
        return "medium"
    return "high"


def scene_age_stale_code() -> ReasonCode:
    """Reason code for a usable but aging Sentinel-2 scene (21-30 days)."""
    return ReasonCode(
        code="SCENE_AGE_STALE",
        label_en="Scene is 21-30 days old, low confidence",
        label_mr="दृश्य 21-30 दिवस जुने आहे, कमी विश्वासार्हता",
    )


def insufficient_evidence_code() -> ReasonCode:
    """Reason code for a plot with no real outcome evidence."""
    return ReasonCode(
        code="INSUFFICIENT_EVIDENCE",
        label_en="INSUFFICIENT EVIDENCE: NEEDS HUMAN REVIEW",
        label_mr="अपुरे पुरावे: मानवीय पुनरावलोकन आवश्यक",
    )


CROP_NOT_DETECTED_NOTE = (
    "vegetation too low to confirm a crop; cause ambiguous (failed crop, fallow, late sowing, mask error)"
)


def crop_not_detected_code() -> ReasonCode:
    """Reason code for low vegetation that cannot confirm a crop (no stress)."""
    return ReasonCode(
        code="CROP_NOT_DETECTED",
        label_en="Vegetation too low to confirm a crop; cause ambiguous",
        label_mr="पिकाची खात्री करण्याइतकी वनस्पती कमी; कारण अस्पष्ट",
    )


def compute_reason_codes(
    evidence_stress_index: int | None,
    claimed_loss_pct: float,
    crop_detected: bool,
    cloud_fraction: float,
    ndvi_sar_conflict_flag: bool,
    rainfall_deficit: bool,
    soil_moisture_low: bool,
) -> list[ReasonCode]:
    codes: list[ReasonCode] = []
    if not crop_detected:
        # Low vegetation cannot confirm a crop; it is not stress evidence, so
        # no claim-direction code (SUPPORTS_CLAIM / OVERSTATES / UNDERSTATES).
        codes.append(crop_not_detected_code())
    elif evidence_stress_index is not None:
        gap = evidence_stress_index - claimed_loss_pct
        if gap <= -settings.GAP_THRESHOLD:
            codes.append(
                ReasonCode(
                    code="CLAIM_OVERSTATES",
                    label_en="Evidence does not support the stated loss",
                    label_mr="पुरावा दाव्यातील नुकसानीला समर्थन देत नाही",
                )
            )
        elif gap >= settings.GAP_THRESHOLD:
            codes.append(
                ReasonCode(
                    code="CLAIM_UNDERSTATES",
                    label_en="Claim understates loss",
                    label_mr="Claim नुकसान कमी दाखवतो",
                )
            )
        else:
            codes.append(
                ReasonCode(
                    code="SUPPORTS_CLAIM",
                    label_en="Evidence supports claim",
                    label_mr="साक्ष दाव्याला समर्थन देते",
                )
            )
    if cloud_fraction > settings.CLOUD_THRESHOLD:
        codes.append(
            ReasonCode(
                code="CLOUD_COVER_HIGH_LOW_CONFIDENCE",
                label_en="High cloud cover, low confidence",
                label_mr="उच्च मेघवरण, कमी विश्वासार्हता",
            )
        )
    if ndvi_sar_conflict_flag:
        codes.append(
            ReasonCode(
                code="NDVI_SAR_CONFLICT",
                label_en="NDVI and SAR conflict",
                label_mr="NDVI आणि SAR मध्ये विरोध",
            )
        )
    if rainfall_deficit:
        codes.append(
            ReasonCode(
                code="RAINFALL_DEFICIT",
                label_en="Rainfall deficit",
                label_mr="पावसाची कमतरता",
            )
        )
    if soil_moisture_low:
        codes.append(
            ReasonCode(
                code="SOIL_MOISTURE_LOW",
                label_en="Low soil moisture",
                label_mr="मातीतील ओलावा कमी",
            )
        )
    return codes


def compute_flag(
    evidence_stress_index: int,
    claimed_loss_pct: float,
    peer_percentile: float | None,
) -> bool:
    """Flag = material gap (either tail) AND peer outlier (either tail).

    A null peer percentile (insufficient evidence or no valid peers) is never
    a peer outlier, so the plot is never flagged.

    gap = evidence_stress_index - claimed_loss_pct
    peer outlier = peer_percentile <= PEER_FLAG_PERCENTILE (low-stress tail)
                   OR peer_percentile >= 100 - PEER_FLAG_PERCENTILE (high-stress tail)

    flag = (|gap| >= GAP_THRESHOLD) AND peer outlier

    Both gap tails fire: overstated claims (gap <= -GAP_THRESHOLD) and
    understated claims (gap >= +GAP_THRESHOLD). Both peer tails fire: a claim
    far below OR far above its peer group counts as an outlier. A claim in the
    middle of its peer group (PEER_FLAG_PERCENTILE < p < 100 - PEER_FLAG_PERCENTILE)
    is not flagged. Thresholds are pilot-tuned defaults.
    """
    if peer_percentile is None:
        return False
    gap = abs(evidence_stress_index - claimed_loss_pct)
    if gap < settings.GAP_THRESHOLD:
        return False
    lower = min(settings.PEER_FLAG_PERCENTILE, 50)
    upper = 100 - lower
    return peer_percentile <= lower or peer_percentile >= upper


def compute_review_priority(
    evidence_stress_index: int,
    confidence: str,
    flagged: bool,
) -> str:
    if flagged and confidence == "low":
        return "high"
    if flagged:
        return "medium"
    return "low"
