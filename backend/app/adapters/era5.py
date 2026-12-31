"""ERA5-Land soil-moisture adapter — context/cause only.

CDS API; ECMWF account required. stress_sm from drier-than-baseline only.
Does NOT drive evidence_stress_index.
"""

from __future__ import annotations

from datetime import date
from typing import Any

import numpy as np

from .base import BaseAdapter, RasterRef, StatResult


class Era5LandAdapter(BaseAdapter):
    def __init__(self):
        super().__init__("ERA5-Land", "era5-land")

    def fetch(self, geometry: dict, start: date, end: date) -> RasterRef:
        return self.offline_sample()

    def compute_statistic(self, geometry: dict, start: date, end: date) -> StatResult:
        ref = self.fetch(geometry, start, end)
        if ref.array is None:
            return StatResult(
                value=0.0,
                provenance=self._provenance(
                    "operational", f"{start.isoformat()} to {end.isoformat()}", "era5-land", offline=ref.offline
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
                    "operational", f"{start.isoformat()} to {end.isoformat()}", "era5-land", offline=ref.offline
                ),
                quality="poor",
                note="no valid soil moisture pixels",
            )

        sm_season = float(np.mean(valid))
        quality = "good"

        return StatResult(
            value=sm_season,
            provenance=self._provenance(
                "operational", f"{start.isoformat()} to {end.isoformat()}", "era5-land", offline=ref.offline
            ),
            quality=quality,
            note="context/cause only; not used in evidence_stress_index",
        )

    def offline_sample_array(self) -> Any:
        arr = np.full((3, 3), 0.28, dtype=np.float32)  # volumetric m3/m3 0-5cm
        return arr

    def offline_sample(self) -> RasterRef:
        return self._load_offline_sample("SYNTHETIC_era5_sample.npy")
