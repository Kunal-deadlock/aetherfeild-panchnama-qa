#!/usr/bin/env python3
"""Catalogue-only check: free terrain-corrected Sentinel-1 (RTC) over both talukas.

Offline default prints the last recorded result from docs. --live queries the
Planetary Computer STAC API (no raster reads, no account) for sentinel-1-rtc
and sentinel-1-grd over the two pilot talukas.

Run from the repo root:
  python scripts/diagnostics/rtc_catalogue_check.py
  python scripts/diagnostics/rtc_catalogue_check.py --live
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[2]
RECORDED = ROOT / "docs" / "diagnostics" / "stage0_results.json"
STAC = "https://planetarycomputer.microsoft.com/api/stac/v1"
TALUKAS = {
    "taluka_A_43QDA": [74.45, 18.40, 74.75, 18.70],
    "taluka_B_43QEA": [75.05, 18.40, 75.35, 18.70],
}


def _search(collection: str, bbox: list[float], start: str, end: str) -> dict:
    body = {
        "collections": [collection],
        "bbox": bbox,
        "datetime": f"{start}T00:00:00Z/{end}T23:59:59Z",
        "limit": 1000,
    }
    req = Request(
        f"{STAC}/search",
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": "AetherField-diagnostics/0.1"},
        method="POST",
    )
    with urlopen(req, timeout=60) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    feats = data.get("features") or []
    assets = sorted((feats[0].get("assets") or {}).keys()) if feats else []
    props = (feats[0].get("properties") or {}) if feats else {}
    return {
        "items": len(feats),
        "first_item": feats[0].get("id") if feats else None,
        "assets": assets[:12],
        "proj_code": props.get("proj:code"),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", action="store_true")
    args = ap.parse_args()
    if not args.live:
        if RECORDED.exists():
            print(RECORDED.read_text(encoding="utf-8"))
            return 0
        print("offline: run with --live to query the Planetary Computer STAC API")
        return 0
    out = {"recorded": "2026-12-31", "stac": STAC, "rtc": {}, "grd": {}}
    for name, bbox in TALUKAS.items():
        out["rtc"][name] = _search("sentinel-1-rtc", bbox, "2017-01-01", "2026-12-31")
        out["grd"][name] = _search("sentinel-1-grd", bbox, "2026-09-01", "2026-09-02")
    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
