"""Local CSV / GeoJSON export helper for scored claims.

LOCAL-ONLY. Exports stay on this machine. No claimant_id field exists anywhere.
Geometry is written ONLY to the local GeoJSON and is treated as identifying
farm data (see README). Every export carries the SYNTHETIC / OFFLINE SAMPLE
label because current adapters are offline stubs.

Usage (from backend/):
    python -m app.export --claims data/SYNTHETIC_claims.csv --out exports
"""

from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path

from app.main import score_claim
from app.schema import ClaimInput, ClaimOutput

SYNTHETIC_LABEL = "SYNTHETIC / OFFLINE SAMPLE"
GEOMETRY_WARNING = f"Geometry is identifying farm data. Local-only export; do not share. {SYNTHETIC_LABEL}."

_NUMERIC_COLUMNS = {"claimed_loss_pct", "flagged", "evidence_stress_index", "peer_percentile"}
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")

CSV_COLUMNS = [
    "claim_id",
    "crop",
    "season",
    "taluka",
    "village",
    "district",
    "claimed_loss_pct",
    "flagged",
    "review_priority",
    "confidence",
    "evidence_stress_index",
    "peer_percentile",
    "reason_codes",
    "reason_codes_en",
    "reason_codes_mr",
    "data_quality_note",
    "data_label",
]


def load_claims_csv(path: str | Path) -> list[ClaimInput]:
    """Read a claims CSV (parse geometry JSON column). Raises ValueError on bad rows."""
    claims: list[ClaimInput] = []
    with open(path, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            data = dict(row)
            data["geometry"] = json.loads(data["geometry"])
            data["claimed_loss_pct"] = float(data["claimed_loss_pct"])
            claims.append(ClaimInput(**data))
    return claims


def _row(claim: ClaimInput, result: ClaimOutput) -> dict:
    return {
        "claim_id": result.claim_id,
        "crop": claim.crop.value if hasattr(claim.crop, "value") else str(claim.crop),
        "season": claim.season.value if hasattr(claim.season, "value") else str(claim.season),
        "taluka": claim.taluka,
        "village": claim.village,
        "district": claim.district,
        "claimed_loss_pct": claim.claimed_loss_pct,
        "flagged": result.flagged,
        "review_priority": result.review_priority,
        "confidence": result.confidence,
        "evidence_stress_index": result.evidence_stress_index,
        "peer_percentile": result.peer_percentile,
        "reason_codes": "|".join(rc.code for rc in result.reason_codes),
        "reason_codes_en": "|".join(rc.label_en for rc in result.reason_codes),
        "reason_codes_mr": "|".join(rc.label_mr for rc in result.reason_codes),
        "data_quality_note": result.data_quality_note or "",
        "data_label": SYNTHETIC_LABEL,
    }


def _csv_safe(column: str, value):
    """Stop spreadsheet formula injection in text fields (numbers are left as-is)."""
    if column not in _NUMERIC_COLUMNS and isinstance(value, str) and value.startswith(_FORMULA_PREFIXES):
        return "'" + value
    return value


def export_results_csv(claims: list[ClaimInput], results: list[ClaimOutput], out_path: str | Path) -> Path:
    """Write scored results to CSV. No geometry, no claimant_id."""
    by_id = {c.claim_id: c for c in claims}
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_COLUMNS)
        writer.writeheader()
        for res in results:
            claim = by_id[res.claim_id]
            writer.writerow({k: _csv_safe(k, v) for k, v in _row(claim, res).items()})
    return out_path


def export_results_geojson(claims: list[ClaimInput], results: list[ClaimOutput], out_path: str | Path) -> Path:
    """Write scored results to GeoJSON. Includes geometry from LOCAL claims only.

    The geometry field is identifying farm data: keep this file local.
    """
    by_id = {c.claim_id: c for c in claims}
    features = []
    for res in results:
        claim = by_id[res.claim_id]
        props = _row(claim, res)
        props["geometry_warning"] = GEOMETRY_WARNING
        features.append(
            {
                "type": "Feature",
                "geometry": claim.geometry,
                "properties": props,
            }
        )
    collection = {
        "type": "FeatureCollection",
        "name": "SYNTHETIC_scored_results",
        "description": (f"LOCAL-ONLY scored results export. {GEOMETRY_WARNING}"),
        "features": features,
    }
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(collection, ensure_ascii=False, indent=2), encoding="utf-8")
    return out_path


def run_export(claims_path: str | Path, out_dir: str | Path) -> dict[str, Path]:
    """Score all claims in a local CSV and write SYNTHETIC_scored_results .csv and .geojson."""
    claims = load_claims_csv(claims_path)
    results = [score_claim(claim) for claim in claims]
    out_dir = Path(out_dir)
    csv_path = export_results_csv(claims, results, out_dir / "SYNTHETIC_scored_results.csv")
    geojson_path = export_results_geojson(claims, results, out_dir / "SYNTHETIC_scored_results.geojson")
    return {"csv": csv_path, "geojson": geojson_path}


def main() -> None:
    parser = argparse.ArgumentParser(description="Local export of scored claims (CSV + GeoJSON).")
    parser.add_argument("--claims", default="data/SYNTHETIC_claims.csv", help="Local claims CSV")
    parser.add_argument("--out", default="exports", help="Output directory (local only)")
    args = parser.parse_args()
    paths = run_export(args.claims, args.out)
    print(f"{SYNTHETIC_LABEL} — local-only export. Do not share. Flags only; never approve/reject.")
    for kind, path in paths.items():
        print(f"{kind}: {path}")


if __name__ == "__main__":
    main()
