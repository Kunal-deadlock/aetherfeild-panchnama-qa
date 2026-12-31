"""Geometry helpers for live adapters (numpy-only; rasterio used in adapters).

Input geometry is GeoJSON in EPSG:4326 (Point or Polygon) per schema.py.
"""

from __future__ import annotations

from typing import Any


def geometry_bounds(geometry: dict) -> tuple[float, float, float, float]:
    """Return (minx, miny, maxx, maxy) for a GeoJSON Point or Polygon."""
    if not isinstance(geometry, dict):
        raise ValueError("geometry must be an object")
    gtype = geometry.get("type")
    coords = geometry.get("coordinates")
    if not coords:
        raise ValueError("geometry has no coordinates")
    if gtype == "Point":
        x, y = float(coords[0]), float(coords[1])
        return (x, y, x, y)
    if gtype == "Polygon":
        ring = coords[0]
        xs = [float(p[0]) for p in ring]
        ys = [float(p[1]) for p in ring]
        return (min(xs), min(ys), max(xs), max(ys))
    raise ValueError(f"unsupported geometry type: {gtype}")


def point_xy(geometry: dict) -> tuple[float, float]:
    if geometry.get("type") != "Point":
        raise ValueError("not a Point geometry")
    return float(geometry["coordinates"][0]), float(geometry["coordinates"][1])


def to_crs(geometry: dict, dst_crs: Any) -> dict:
    """Transform a GeoJSON geometry from EPSG:4326 to the raster CRS."""
    if not dst_crs:
        return geometry
    from rasterio.warp import transform_geom

    try:
        return transform_geom("EPSG:4326", dst_crs, geometry)
    except Exception:
        return geometry
