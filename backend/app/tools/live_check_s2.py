"""Manual live check for Sentinel-2 L2A via CDSE (uses your .env credentials).

Run from ``backend/``:

    python -m app.tools.live_check_s2 --lat 18.5 --lon 74.5 --date 2026-07-15
    python -m app.tools.live_check_s2 --lat 18.5 --lon 74.5 --date 2026-07-15 --asset B04_10m
    python -m app.tools.live_check_s2 --lat 18.5 --lon 74.5 --date 2026-07-15 --full

What it does (one real run, small download):
1. STAC search for the least-cloudy Sentinel-2 L2A scene near the point
   (window = date +/- S2_SEARCH_PAD_DAYS, default 5 days each side).
2. Token request (password grant, client_id=cdse-public) with
   CDSE_USERNAME / CDSE_PASSWORD from backend/.env.
3. Downloads ONE asset once (default SCL_20m, about 5 MB; B04_10m/B08_10m are
   about 130-135 MB each), then opens it with rasterio.
4. With ``--full``: also runs the full adapter (B04 + B08 + SCL) and prints
   NDVI, cloud fraction and provenance.

The password and the token are never printed. Credentials come only from .env.
Exit code 0 = check passed, 1 = check failed, 2 = credentials missing.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import date
from pathlib import Path
from typing import Any

from app.adapters.http import CachedHttpClient, cache_root
from app.adapters.sentinel2_live import Sentinel2LiveAdapter
from app.deps import settings


def _asset_cache_info(client: CachedHttpClient, item: dict, asset: str) -> tuple[str, str, bool]:
    href = Sentinel2LiveAdapter._asset_href(item, asset)
    suffix = ".jp2" if href.lower().split("?")[0].endswith(".jp2") else ".bin"
    key = f"s2-asset:{item.get('id', 'unknown')}:{asset}"
    path, _meta = client._paths(key, suffix)
    fresh = False
    if path.exists():
        try:
            fresh = (time.time() - path.stat().st_mtime) < float(settings.CACHE_TTL_SECONDS)
        except OSError:
            fresh = False
    return key, suffix, fresh


def run_live_check(
    lat: float,
    lon: float,
    day: date,
    *,
    asset: str = "SCL_20m",
    full: bool = False,
    cache_dir: Path | str | None = None,
    client: CachedHttpClient | None = None,
    adapter: Sentinel2LiveAdapter | None = None,
) -> dict[str, Any]:
    """Run the live check and return a JSON-safe result dict (no secrets)."""
    result: dict[str, Any] = {
        "ok": False,
        "point": {"lat": lat, "lon": lon},
        "date": day.isoformat(),
        "steps": {},
    }
    if not (settings.CDSE_USERNAME and settings.CDSE_PASSWORD):
        result["failed_step"] = "credentials"
        result["error"] = "missing CDSE_USERNAME or CDSE_PASSWORD in backend/.env"
        return result

    cache_path = Path(cache_dir) if cache_dir is not None else (cache_root() / "live_check")
    client = client or CachedHttpClient(cache_dir=cache_path)
    adapter = adapter or Sentinel2LiveAdapter(http_client=client)
    geometry = {"type": "Point", "coordinates": [lon, lat]}

    # 1) STAC search
    try:
        items = adapter.search_items(geometry, day, day)
        picked = adapter.pick_scene(items)
        result["steps"]["stac_search"] = {
            "collection": "sentinel-2-l2a",
            "endpoint": f"{settings.CDSE_STAC_URL.rstrip('/')}/search",
            "pad_days": settings.S2_SEARCH_PAD_DAYS,
            "items": len(items),
        }
        if picked is None:
            result["failed_step"] = "stac_search"
            result["error"] = "no Sentinel-2 L2A scene found in the padded date window"
            return result
        props = picked.get("properties") or {}
        result["steps"]["scene"] = {
            "item_id": picked.get("id"),
            "datetime": props.get("datetime"),
            "processing_version": props.get("processing:version"),
            "eo_cloud_cover_pct": props.get("eo:cloud_cover"),
        }
    except Exception as exc:  # noqa: BLE001 - report class/status only
        result["failed_step"] = "stac_search"
        result["error"] = _safe_error(exc)
        return result

    # 2) Token (value never stored in result)
    try:
        t0 = time.time()
        adapter._access_token()
        result["steps"]["token"] = {
            "ok": True,
            "grant_type": "password",
            "client_id": settings.CDSE_CLIENT_ID,
            "elapsed_s": round(time.time() - t0, 2),
            "note": "token and password are not printed",
        }
    except Exception as exc:  # noqa: BLE001
        result["failed_step"] = "token"
        result["error"] = _safe_error(exc)
        return result

    # 3) Download one asset once
    try:
        _key, _suffix, was_cached = _asset_cache_info(client, picked, asset)
        t0 = time.time()
        path = adapter._asset_file(picked, asset)
        elapsed = round(time.time() - t0, 2)
        size = path.stat().st_size
        info: dict[str, Any] = {
            "asset": asset,
            "file": path.name,
            "bytes": size,
            "mib": round(size / (1024 * 1024), 2),
            "seconds": elapsed,
            "from_cache": bool(was_cached),
            "href_kind": "alternate.https",
        }
        try:
            import rasterio

            with rasterio.open(path) as ds:
                info["raster"] = {
                    "driver": ds.driver,
                    "shape": [ds.height, ds.width],
                    "dtype": ds.dtypes[0],
                    "crs": str(ds.crs),
                }
        except Exception as exc:  # noqa: BLE001
            info["raster_error"] = type(exc).__name__
        result["steps"]["download"] = info
    except Exception as exc:  # noqa: BLE001
        result["failed_step"] = "download"
        result["error"] = _safe_error(exc)
        return result

    # 4) Optional full adapter run (B04 + B08 + SCL)
    if full:
        try:
            t0 = time.time()
            stat = adapter.compute_statistic(geometry, day, day)
            note = stat.note or ""
            cf = None
            if "cloud_fraction=" in note:
                try:
                    cf = float(note.split("cloud_fraction=")[1].split(";")[0])
                except ValueError:
                    cf = None
            result["steps"]["full_stat"] = {
                "ndvi": stat.value,
                "cloud_fraction": cf,
                "quality": stat.quality,
                "seconds": round(time.time() - t0, 2),
                "provenance": stat.provenance,
                "note": note,
            }
        except Exception as exc:  # noqa: BLE001
            result["steps"]["full_stat"] = {"error": _safe_error(exc)}

    result["ok"] = True
    return result


def _safe_error(exc: Exception) -> str:
    status = getattr(exc, "status_code", None)
    name = type(exc).__name__
    return f"{name} HTTP {status}" if status else name


def _format_text(result: dict[str, Any]) -> str:
    lines = [
        f"Sentinel-2 L2A live check — point ({result['point']['lat']}, {result['point']['lon']}), date {result['date']}",
    ]
    steps = result.get("steps", {})
    if "stac_search" in steps:
        st = steps["stac_search"]
        lines.append(f"1. STAC search: {st['items']} scene(s) within +/- {st['pad_days']} days")
    if "scene" in steps:
        sc = steps["scene"]
        lines.append(
            f"   selected: {sc['item_id']} | {sc['datetime']} | cloud {sc['eo_cloud_cover_pct']} % "
            f"| baseline {sc['processing_version']}"
        )
    if "token" in steps:
        lines.append(f"2. Token: OK ({steps['token']['elapsed_s']} s; value not shown)")
    if "download" in steps:
        d = steps["download"]
        raster = d.get("raster")
        lines.append(
            f"3. Download {d['asset']}: {d['bytes']} bytes ({d['mib']} MiB) in {d['seconds']} s, "
            f"{'from cache' if d['from_cache'] else 'downloaded now'}"
        )
        if raster:
            lines.append(f"   raster: {raster['driver']} {raster['shape']} {raster['dtype']} {raster['crs']}")
        elif d.get("raster_error"):
            lines.append(f"   raster open failed: {d['raster_error']}")
    if "full_stat" in steps:
        fs = steps["full_stat"]
        if "error" in fs:
            lines.append(f"4. Full adapter: failed ({fs['error']})")
        else:
            lines.append(
                f"4. Full adapter: NDVI {fs['ndvi']} | cloud_fraction {fs['cloud_fraction']} "
                f"| quality {fs['quality']} | {fs['seconds']} s"
            )
            lines.append(
                "   NOTE: live NDVI anomaly uses a SYNTHETIC baseline until a real multi-year baseline exists "
                "(BASELINE SYNTHETIC - NOT FOR INTERPRETATION)."
            )
    if not result.get("ok"):
        lines.append(f"FAILED at step '{result.get('failed_step')}': {result.get('error')}")
    else:
        lines.append("Result: OK")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m app.tools.live_check_s2",
        description="Test CDSE token + one Sentinel-2 L2A asset download (uses backend/.env credentials).",
    )
    parser.add_argument("--lat", type=float, default=18.5, help="latitude, EPSG:4326 (default 18.5)")
    parser.add_argument("--lon", type=float, default=74.5, help="longitude, EPSG:4326 (default 74.5)")
    parser.add_argument("--date", default=date.today().isoformat(), help="claim date YYYY-MM-DD (default today)")
    parser.add_argument(
        "--asset",
        default="SCL_20m",
        choices=["SCL_20m", "B04_10m", "B08_10m"],
        help="asset to download once (default SCL_20m, about 5 MB)",
    )
    parser.add_argument("--full", action="store_true", help="also run the full adapter (B04 + B08 + SCL)")
    parser.add_argument("--cache-dir", default=None, help="cache directory (default backend/.cache/live_check)")
    parser.add_argument("--json", action="store_true", help="print JSON instead of text")
    args = parser.parse_args(argv)

    try:
        day = date.fromisoformat(args.date)
    except ValueError:
        print("Invalid --date; use YYYY-MM-DD", file=sys.stderr)
        return 1

    result = run_live_check(
        args.lat,
        args.lon,
        day,
        asset=args.asset,
        full=args.full,
        cache_dir=args.cache_dir,
    )
    if args.json:
        print(json.dumps(result, indent=2, default=str))
    else:
        print(_format_text(result))
    if result.get("ok"):
        return 0
    return 2 if result.get("failed_step") == "credentials" else 1


if __name__ == "__main__":
    raise SystemExit(main())
