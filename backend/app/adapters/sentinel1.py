"""Sentinel-1 GRD adapter — offline stub (SAR context only; no SAR baseline).

Absolute sigma0 is not scored. The live route is sentinel1_cog.py.
"""

from __future__ import annotations

from datetime import date
from typing import Any

import numpy as np

from .base import BaseAdapter, RasterRef, StatResult

try:  # pragma: no cover - GIS wheels may be absent
    import rasterio  # type: ignore

    HAS_RASTERIO = True
except Exception:  # pragma: no cover
    rasterio = None  # type: ignore
    HAS_RASTERIO = False


class Sentinel1Adapter(BaseAdapter):
    def __init__(self):
        super().__init__("Sentinel-1 GRD", "sentinel-1-grd")

    def fetch(self, geometry: dict, start: date, end: date) -> RasterRef:
        return self.offline_sample()

    def compute_statistic(self, geometry: dict, start: date, end: date) -> StatResult:
        """Return labelled offline SAR context (absolute sigma0, not scored)."""
        ref = self.fetch(geometry, start, end)
        if ref.array is None:
            return StatResult(
                value=0.0,
                provenance=self._provenance(
                    "GRD", f"{start.isoformat()} to {end.isoformat()}", "sentinel1", offline=ref.offline
                ),
                quality="poor",
                note="no raster available (offline sample only)",
            )

        arr = np.asarray(ref.array).astype(np.float32)
        valid = arr[np.isfinite(arr)]
        if valid.size == 0:
            return StatResult(
                value=0.0,
                provenance=self._provenance(
                    "GRD", f"{start.isoformat()} to {end.isoformat()}", "sentinel1", offline=ref.offline
                ),
                quality="poor",
                note="no valid SAR pixels",
            )

        # Backscatter change proxy: mean dB over window; lower = more vegetation loss
        change_db = float(np.median(valid))
        return StatResult(
            value=change_db,
            provenance=self._provenance(
                "GRD", f"{start.isoformat()} to {end.isoformat()}", "sentinel1", offline=ref.offline
            ),
            quality="marginal",
            note="SAR context only; no SAR baseline; absolute sigma0 not scored",
        )

    def offline_sample_array(self) -> Any:
        # SYNTHETIC offline stub: near-zero change -> low SAR stress (NDVI is primary)
        arr = np.full((8, 8), 0.0, dtype=np.float32)
        return arr

    def offline_sample(self) -> RasterRef:
        return self._load_offline_sample("SYNTHETIC_sentinel1_sample.npy")
