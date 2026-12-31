"""NISAR L4 100 m soil-moisture adapter — context/cause only, fallback ERA5-Land.

Bhoonidhi portal; registration required. Beta v1.0.0 provisional; accuracy
not yet validated.
"""

from __future__ import annotations

from datetime import date
from typing import Any

import numpy as np

from .base import BaseAdapter, RasterRef, StatResult


class NisarAdapter(BaseAdapter):
    def __init__(self):
        super().__init__("NISAR L4 SM", "nisar-l4-sm-100m")

    def fetch(self, geometry: dict, start: date, end: date) -> RasterRef:
        return self.offline_sample()

    def compute_statistic(self, geometry: dict, start: date, end: date) -> StatResult:
        ref = self.fetch(geometry, start, end)
        if ref.array is None:
            return StatResult(
                value=0.0,
                provenance=self._provenance(
                    "Beta v1.0.0", f"{start.isoformat()} to {end.isoformat()}", "nisar", offline=ref.offline
                ),
                quality="poor",
                note="no raster available (offline sample only); beta quality",
            )

        arr = np.asarray(ref.array).astype(np.float32)
        valid = arr[np.isfinite(arr)]
        if valid.size == 0:
            return StatResult(
                value=0.0,
                provenance=self._provenance(
                    "Beta v1.0.0", f"{start.isoformat()} to {end.isoformat()}", "nisar", offline=ref.offline
                ),
                quality="poor",
                note="no valid soil moisture pixels",
            )

        sm_season = float(np.mean(valid))
        quality = "marginal"  # beta quality per release notes

        return StatResult(
            value=sm_season,
            provenance=self._provenance(
                "Beta v1.0.0", f"{start.isoformat()} to {end.isoformat()}", "nisar", offline=ref.offline
            ),
            quality=quality,
            note="NISAR L4 Beta v1.0.0; fallback to ERA5-Land if unavailable/poor",
        )

    def offline_sample_array(self) -> Any:
        arr = np.full((2, 2), 0.26, dtype=np.float32)  # volumetric m3/m3 0-5cm
        return arr

    def offline_sample(self) -> RasterRef:
        return self._load_offline_sample("SYNTHETIC_nisar_sample.npy")
