"""CHIRPS v3 rainfall adapter — context/cause only.

Free, no API key. rainfall deficit vs normal drives stress_rain; does NOT
drive the main evidence stress index.
"""

from __future__ import annotations

from datetime import date
from typing import Any

import numpy as np

from .base import BaseAdapter, RasterRef, StatResult


class ChirpsAdapter(BaseAdapter):
    def __init__(self):
        super().__init__("CHIRPS v3", "chirps-v3")

    def fetch(self, geometry: dict, start: date, end: date) -> RasterRef:
        return self.offline_sample()

    def compute_statistic(self, geometry: dict, start: date, end: date) -> StatResult:
        ref = self.fetch(geometry, start, end)
        if ref.array is None:
            return StatResult(
                value=0.0,
                provenance=self._provenance(
                    "v3", f"{start.isoformat()} to {end.isoformat()}", "chirps", offline=ref.offline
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
                    "v3", f"{start.isoformat()} to {end.isoformat()}", "chirps", offline=ref.offline
                ),
                quality="poor",
                note="no valid rainfall pixels",
            )

        rain_season = float(np.sum(valid))
        quality = "good"

        return StatResult(
            value=rain_season,
            provenance=self._provenance(
                "v3", f"{start.isoformat()} to {end.isoformat()}", "chirps", offline=ref.offline
            ),
            quality=quality,
            note="context/cause only; not used in evidence_stress_index",
        )

    def offline_sample_array(self) -> Any:
        arr = np.full((4, 4), 5.0, dtype=np.float32)  # daily mm over window
        return arr

    def offline_sample(self) -> RasterRef:
        return self._load_offline_sample("SYNTHETIC_chirps_sample.npy")
