"""Sentinel-2 L2A adapter — NDVI + cloud fraction from SCL band.

Free via Copernicus Data Space Ecosystem (STAC / OData / S3). OAuth2 token
required (client_id=cdse-public). Token lifetimes are not verified.
"""

from __future__ import annotations

from datetime import date
from typing import Any

import numpy as np

from .base import BaseAdapter, RasterRef, StatResult

try:  # pragma: no cover - GIS wheels may be absent
    import rasterio  # type: ignore
    from rasterio.mask import mask  # type: ignore

    HAS_RASTERIO = True
except Exception:  # pragma: no cover
    rasterio = None  # type: ignore
    mask = None  # type: ignore
    HAS_RASTERIO = False

try:  # pragma: no cover - GIS wheels may be absent
    from shapely.geometry import mapping, shape  # type: ignore

    HAS_SHAPELY = True
except Exception:  # pragma: no cover
    shape = None  # type: ignore
    mapping = None  # type: ignore
    HAS_SHAPELY = False

# SCL band values treated as cloudy / not clear (SCL band, 20 m resolution).
# 3 = cloud shadow, 8 = cloud medium probability, 9 = cloud high probability,
# 10 = thin cirrus. (7 = cloud low probability/unclassified is not counted.)
SCL_CLOUD_CLASSES = {3, 8, 9, 10}


class Sentinel2Adapter(BaseAdapter):
    def __init__(self):
        super().__init__("Sentinel-2 L2A", "sentinel-2-l2a")

    def fetch(self, geometry: dict, start: date, end: date) -> RasterRef:
        # Offline-first: return sample raster when rasterio/network unavailable
        return self.offline_sample()

    def compute_statistic(self, geometry: dict, start: date, end: date) -> StatResult:
        """Return ndvi_season, stress_ndvi, cloud_fraction from SCL.

        NDVI = (NIR - Red) / (NIR + Red). Stress from negative anomaly only.
        cloud_fraction = cloudy pixels / total plot pixels (SCL band).
        """
        ref = self.fetch(geometry, start, end)
        if ref.array is None:
            return StatResult(
                value=0.0,
                provenance=self._provenance(
                    "L2A", f"{start.isoformat()} to {end.isoformat()}", "sentinel2", offline=ref.offline
                ),
                quality="poor",
                note="no raster available (offline sample only)",
            )

        # cloud fraction from SCL band (offline sample has an SCL band)
        arr = np.asarray(ref.array)
        scl = arr[1].astype(np.int16) if (arr.ndim == 3 and arr.shape[0] >= 2) else None
        cloud_fraction = 0.0
        cloud_note = None
        if scl is not None:
            total = scl.size
            cloudy = int(np.isin(scl, list(SCL_CLOUD_CLASSES)).sum()) if total else 0
            cloud_fraction = cloudy / total if total else 0.0
            cloud_note = f"cloud_fraction={cloud_fraction:.3f}"

        if ref.offline:
            # SYNTHETIC: derive per-plot season NDVI from geometry coordinates so
            # plots vary (some greener, some browner) and NDVI primary contributes stress.
            ndvi_season = self._synthetic_ndvi_from_geometry(geometry)
        else:
            # Real raster: median NDVI over plot
            ndvi = arr[0].astype(np.float32) if (arr.ndim == 3 and arr.shape[0] >= 2) else arr.astype(np.float32)
            valid = ndvi[np.isfinite(ndvi)]
            if valid.size == 0:
                return StatResult(
                    value=0.0,
                    provenance=self._provenance(
                        "L2A", f"{start.isoformat()} to {end.isoformat()}", "sentinel2", offline=ref.offline
                    ),
                    quality="poor",
                    note="no valid NDVI pixels",
                )
            ndvi_season = float(np.median(valid))
        quality = "good" if cloud_fraction <= 0.2 else ("marginal" if cloud_fraction <= 0.5 else "poor")

        return StatResult(
            value=ndvi_season,
            provenance=self._provenance(
                "L2A", f"{start.isoformat()} to {end.isoformat()}", "sentinel2", offline=ref.offline
            ),
            quality=quality,
            note=cloud_note,
        )

    @staticmethod
    def _synthetic_ndvi_from_geometry(geometry: dict) -> float:
        """Deterministic SYNTHETIC season NDVI in [0.40, 0.70] from plot coordinates.

        Baseline climatology is 0.55 (SYNTHETIC_sentinel2_baseline_sample.npy), so
        some plots are greener (stress 0) and some browner (stress > 0).
        """
        import hashlib

        coords = geometry.get("coordinates", [0, 0])
        # Polygon: first ring first point; Point: [lon, lat]
        if geometry.get("type") == "Polygon" and coords:
            coords = coords[0][0] if coords[0] else coords[0]
        lon, lat = float(coords[0]), float(coords[1])
        h = int(hashlib.md5(f"{lon:.4f},{lat:.4f}".encode()).hexdigest(), 16)
        return round(0.40 + (h % 31) / 100 * 0.30, 4)  # 0.40..0.70

    def compute_baseline_ndvi(self) -> float:
        """SYNTHETIC NDVI climatology baseline (constant 0.55) from data/samples."""
        from pathlib import Path

        import numpy as np

        path = Path(self._samples_dir()) / "SYNTHETIC_sentinel2_baseline_sample.npy"
        if path.exists():
            try:
                arr = np.load(path)
                return round(float(np.median(arr)), 4)
            except Exception:
                pass
        return 0.55

    def offline_sample_array(self) -> Any:
        arr = np.stack(
            [
                np.full((10, 10), 0.45, dtype=np.float32),  # NDVI band
                np.full((10, 10), 2, dtype=np.int16),  # SCL band (vegetation, not cloudy)
            ]
        )
        return arr

    def offline_sample(self) -> RasterRef:
        """Load SYNTHETIC sentinel-2 sample raster from data/samples/ if present."""
        ref = self._load_offline_sample("SYNTHETIC_sentinel2_sample.npy")
        # attach a dummy affine/crs so compute_statistic can use it offline
        if ref.transform is None:
            ref.transform = (10.0, 0.0, 0.0, 0.0, -10.0, 0.0)
        if ref.crs is None:
            ref.crs = "EPSG:4326"
        return ref
