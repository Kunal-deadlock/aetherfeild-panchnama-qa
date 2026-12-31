"""Validation module: field re-check agreement / precision / recall.

A flag is correct ONLY if the field re-check finds the claim materially
inaccurate: claimed loss overstated, understated, or crop absent.
field_loss_pct is the reference value.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.schema import FieldFinding


@dataclass
class RecheckRecord:
    claim_id: str
    field_loss_pct: float
    field_finding: FieldFinding
    notes: str | None = None


def is_materially_inaccurate(
    claimed_loss_pct: float,
    field_loss_pct: float,
    crop_absent: bool,
    gap_threshold: float = 20.0,
) -> bool:
    """True if claim is materially inaccurate.

    Materially inaccurate = overstated, understated, or crop absent.
    Compared against evidence_stress_index definition of accuracy (gap vs
    claimed_loss_pct using field_loss_pct as reference).
    """
    if crop_absent:
        return True
    gap = abs(field_loss_pct - claimed_loss_pct)
    return gap >= gap_threshold


def validate_flags(
    flags: dict[str, bool],
    recheck_records: list[RecheckRecord],
    claimed_loss_by_claim: dict[str, float],
    crop_absent_by_claim: dict[str, bool],
    gap_threshold: float = 20.0,
) -> dict[str, Any]:
    """Compute agreement_rate, precision, recall on materially-inaccurate definition.

    - agreement_rate = flags matching field findings / total re-checked
    - precision = confirmed flags / total flags (confirmed = flag correct per
      materially-inaccurate definition)
    - recall = random control sample of unflagged plots; how many had material
      loss (missed by tool)
    """
    total = len(recheck_records)
    if total == 0:
        return {"agreement_rate": 0.0, "precision": 0.0, "recall": 0.0, "total_rechecked": 0}

    # Agreement: flag matches field finding (flagged == materially inaccurate)
    agreements = 0
    confirmed_flags = 0
    total_flags = 0

    unflagged_with_loss = 0
    unflagged_sampled = 0

    for rec in recheck_records:
        claim_id = rec.claim_id
        claimed = claimed_loss_by_claim.get(claim_id, 0.0)
        crop_absent = crop_absent_by_claim.get(claim_id, False)
        materially_inaccurate = is_materially_inaccurate(
            claimed,
            rec.field_loss_pct,
            crop_absent,
            gap_threshold,
        )
        flagged = flags.get(claim_id, False)

        # agreement
        if flagged == materially_inaccurate:
            agreements += 1

        # precision: confirmed flags / total flags
        if flagged:
            total_flags += 1
            if materially_inaccurate:
                confirmed_flags += 1

        # recall: sample of unflagged plots
        if not flagged:
            unflagged_sampled += 1
            if materially_inaccurate:
                unflagged_with_loss += 1

    agreement_rate = agreements / total
    precision = confirmed_flags / total_flags if total_flags else 0.0
    recall = unflagged_with_loss / unflagged_sampled if unflagged_sampled else 0.0

    return {
        "agreement_rate": round(agreement_rate, 4),
        "precision": round(precision, 4),
        "recall": round(recall, 4),
        "total_rechecked": total,
        "total_flags": total_flags,
        "confirmed_flags": confirmed_flags,
        "unflagged_sampled": unflagged_sampled,
        "unflagged_with_loss": unflagged_with_loss,
        "gap_threshold": gap_threshold,
    }


def validation_summary(
    flags: dict[str, bool],
    recheck_records: list[RecheckRecord],
    claimed_loss_by_claim: dict[str, float],
    crop_absent_by_claim: dict[str, bool],
    pilot_target: float = 0.70,
    gap_threshold: float = 20.0,
) -> dict[str, Any]:
    result = validate_flags(
        flags,
        recheck_records,
        claimed_loss_by_claim,
        crop_absent_by_claim,
        gap_threshold,
    )
    result["pilot_target"] = pilot_target
    result["meets_target"] = result["agreement_rate"] >= pilot_target
    return result
