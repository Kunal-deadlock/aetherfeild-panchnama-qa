"""Compare Sentinel-2 L2A NDVI + cloud fraction between the COG route (Earth

Search) and the CDSE OData download route, for the same plot geometry and
window. Run from ``backend/`` with ``CDSE_USERNAME`` / ``CDSE_PASSWORD`` in
``.env``:

    python -m app.tools.s2_route_compare --point 18.55,74.60 --start 2026-06-15 --end 2026-09-12

Prints NDVI, cloud fraction, scene id, baseline and the difference for both
routes. Treat the routes as equivalent only if |NDVI_cog - NDVI_odata| <= 0.02.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date

from app.adapters.sentinel2_cog import Sentinel2CogAdapter
from app.adapters.sentinel2_live import Sentinel2LiveAdapter


def _point(lat, lon):
    return {"type": "Point", "coordinates": [lon, lat]}


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Compare COG vs CDSE OData S2 routes")
    p.add_argument("--point", required=True, help="LAT,LON")
    p.add_argument("--start", required=True)
    p.add_argument("--end", required=True)
    args = p.parse_args(argv)

    lat_s, lon_s = args.point.split(",", 1)
    geom = _point(float(lat_s), float(lon_s))
    start = date.fromisoformat(args.start)
    end = date.fromisoformat(args.end)

    cog = Sentinel2CogAdapter()
    cog_res = cog.compute_statistic(geom, start, end)

    odata = Sentinel2LiveAdapter()
    odata_res = odata.compute_statistic(geom, start, end)

    def _cloud(note):
        if note and "cloud_fraction=" in note:
            try:
                return float(note.split("cloud_fraction=")[1].split(";")[0])
            except ValueError:
                return None
        return None

    out = {
        "window": f"{start.isoformat()} to {end.isoformat()}",
        "cog": {
            "ndvi": cog_res.value,
            "cloud_fraction": _cloud(cog_res.note),
            "scene_item_id": (cog_res.provenance or {}).get("item_id"),
            "acquisition_date": (cog_res.provenance or {}).get("acquisition_date"),
            "processing_baseline": (cog_res.provenance or {}).get("version"),
            "route": (cog_res.provenance or {}).get("route"),
            "fallback": (cog_res.provenance or {}).get("live_fallback_reason"),
        },
        "odata": {
            "ndvi": odata_res.value,
            "cloud_fraction": _cloud(odata_res.note),
            "scene_item_id": (odata_res.provenance or {}).get("item_id"),
            "acquisition_date": (odata_res.provenance or {}).get("acquisition_date"),
            "processing_baseline": (odata_res.provenance or {}).get("version")
            or (odata_res.provenance or {}).get("processing:version"),
            "route": (odata_res.provenance or {}).get("route"),
            "fallback": (odata_res.provenance or {}).get("live_fallback_reason"),
        },
    }
    if out["cog"]["ndvi"] is not None and out["odata"]["ndvi"] is not None:
        out["ndvi_difference"] = round(abs(out["cog"]["ndvi"] - out["odata"]["ndvi"]), 4)
        out["equivalent_within_0.02"] = out["ndvi_difference"] <= 0.02
    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
