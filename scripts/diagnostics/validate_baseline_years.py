#!/usr/bin/env python3
"""Validate taluka A baseline year gaps against a second STAC source.

Offline default reads backend/data/s2_baseline_c1.json. --live queries both
Earth Search (sentinel-2-c1-l2a, the baseline source) and CDSE STAC
(sentinel-2-l2a, second source) for the kharif window in 2022 and 2024.

Run from the repo root:
  python scripts/diagnostics/validate_baseline_years.py
  python scripts/diagnostics/validate_baseline_years.py --live
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[2]
BASELINE = ROOT / "backend" / "data" / "s2_baseline_c1.json"
BBOX_A = [74.45, 18.40, 74.75, 18.70]
YEARS = (2022, 2024)
SOURCES = {
    "earth_search_c1": ("https://earth-search.aws.element84.com/v1/search", "sentinel-2-c1-l2a"),
    "cdse_stac": ("https://stac.dataspace.copernicus.eu/v1/search", "sentinel-2-l2a"),
}


def _search(url: str, collection: str, year: int) -> dict:
    body = {
        "collections": [collection],
        "bbox": BBOX_A,
        "datetime": f"{year}-06-15T00:00:00Z/{year}-09-12T23:59:59Z",
        "limit": 200,
    }
    req = Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": "AetherField-diagnostics/0.1"},
        method="POST",
    )
    with urlopen(req, timeout=60) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    feats = data.get("features") or []
    return {
        "matched": (data.get("context") or {}).get("matched", data.get("numberMatched", len(feats))),
        "returned": len(feats),
        "first_items": [f.get("id") for f in feats[:3]],
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", action="store_true")
    args = ap.parse_args()
    out = {"baseline_file": "backend/data/s2_baseline_c1.json", "taluka": "taluka_A_43QDA"}
    if BASELINE.exists():
        data = json.loads(BASELINE.read_text(encoding="utf-8"))
        years = (data.get("talukas") or {}).get("taluka_A_43QDA", {}).get("years", {})
        out["baseline_years"] = {
            "present": sorted(years),
            "2022_present": "2022" in years,
            "2024_status": (years.get("2024") or {}).get("status"),
            "2024_reason": (years.get("2024") or {}).get("reason"),
        }
    if args.live:
        out["live"] = {}
        for year in YEARS:
            out["live"][str(year)] = {}
            for name, (url, collection) in SOURCES.items():
                out["live"][str(year)][name] = _search(url, collection, year)
    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
