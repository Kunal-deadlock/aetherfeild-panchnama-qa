from datetime import date
from enum import Enum
from typing import Any, List, Optional

from pydantic import BaseModel, ConfigDict, Field


class Season(str, Enum):
    kharif = "kharif"
    rabi = "rabi"
    summer = "summer"


class FieldFinding(str, Enum):
    loss_confirmed = "loss_confirmed"
    loss_not_confirmed = "loss_not_confirmed"
    partial = "partial"


class ClaimInput(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    claim_id: str = Field(..., description="Anonymised claim id, e.g. CLAIM-0001")
    plot_id: str = Field(..., description="Anonymised plot reference")
    geometry: dict = Field(..., description="GeoJSON Polygon or Point geometry (treated as identifying)")
    crop: str = Field(..., description="e.g. soybean, cotton")
    season: Season = Field(..., description="kharif / rabi / summer")
    claimed_loss_pct: float = Field(..., ge=0, le=100, description="Claimed crop loss 0-100")
    taluka: str = Field(..., description="Maharashtra taluka")
    village: str = Field(..., description="Village")
    district: str = Field(..., description="District")
    claim_date: date = Field(..., description="Claim date ISO")


class IndicatorOutput(BaseModel):
    name: str
    type: str  # "outcome" | "context"
    stress: Optional[float] = Field(default=None, ge=0, le=1)
    value: Optional[float] = None
    baseline: Optional[float] = None
    anomaly: Optional[float] = None
    quality: str = Field(..., description="good | marginal | poor")
    provenance: dict[str, Any]
    note: Optional[str] = None


class ReasonCode(BaseModel):
    code: str
    label_en: str
    label_mr: str


class ClaimOutput(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    claim_id: str
    evidence_stress_index: Optional[int] = Field(
        default=None,
        ge=0,
        le=100,
        description="Renamed from disagreement_score; null when evidence is insufficient",
    )
    evidence_status: Optional[str] = Field(
        default=None,
        description="INSUFFICIENT EVIDENCE: NEEDS HUMAN REVIEW when no real outcome evidence is available",
    )
    confidence: str = Field(..., description="high | medium | low")
    review_priority: str = Field(..., description="high | medium | low")
    peer_percentile: Optional[float] = Field(
        default=None,
        ge=0,
        le=100,
        description="Mid-rank peer percentile 0-100; null for insufficient evidence or no valid peers",
    )
    queue: str = Field(
        default="SCORED",
        description="SCORED (in the ranked review queue) | NO_EVIDENCE (separate context-only section)",
    )
    no_evidence_reason: Optional[str] = Field(
        default=None,
        description=(
            "Sub-reason for NO_EVIDENCE: LOW_VEGETATION (CROP_NOT_DETECTED; "
            "shown first) | CLOUD_OR_INSUFFICIENT_EVIDENCE; null when SCORED"
        ),
    )
    ndvi_scene_age_days: Optional[int] = Field(
        default=None,
        ge=0,
        description="Days between the chosen Sentinel-2 scene date and the claim date",
    )
    ndvi_scene_age_band: Optional[str] = Field(
        default=None,
        description="0-10d | 11-20d | 21-30d | over-30d (null when no real scene date)",
    )
    reason_codes: List[ReasonCode]
    indicators: List[IndicatorOutput]
    data_quality_note: Optional[str] = None
    flagged: bool


class RecheckRow(BaseModel):
    claim_id: str
    field_loss_pct: float = Field(..., ge=0, le=100)
    field_finding: FieldFinding
    notes: Optional[str] = None


class BatchScoreRequest(BaseModel):
    claims: List[ClaimInput] = Field(..., min_length=1, max_length=500)


class BatchScoreResponse(BaseModel):
    count: int
    results: List[ClaimOutput]
    note: str = (
        "Review flags only — never approve/reject. Outputs built on sample rasters are SYNTHETIC / OFFLINE SAMPLE."
    )


class ValidateRequest(BaseModel):
    claims: List[ClaimInput] = Field(..., min_length=1, max_length=500)
    recheck: List[RecheckRow] = Field(..., min_length=1, max_length=500)


class ValidationSummary(BaseModel):
    total_rechecked: int
    agreement_rate: float
    precision: float
    recall: float
    total_flags: int = 0
    confirmed_flags: int = 0
    unflagged_sampled: int = 0
    unflagged_with_loss: int = 0
    gap_threshold: float = 20.0
    pilot_target: float = 0.70
    meets_target: bool


class HealthResponse(BaseModel):
    status: str
    version: str = "0.1.0"
    mode: str = "offline-capable"
