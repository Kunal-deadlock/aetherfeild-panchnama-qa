"""Abstract adapter interface for free earth-observation sources.

Each source is wrapped behind this interface so it can be swapped or run
offline. Offline sample-raster paths work with numpy only where possible,
so tests run if GIS wheels fail.
"""

from __future__ import annotations

import os
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import date
from typing import Any, Optional


@dataclass
class RasterRef:
    """Lightweight reference to raster data.

    When GIS wheels are unavailable, `array` may be a numpy ndarray and
    `transform`/`crs` are None. Adapters must degrade gracefully.
    """

    source: str
    collection: str
    acquisition_start: date
    acquisition_end: date
    array: Optional[Any] = None  # numpy ndarray when available
    transform: Optional[Any] = None
    crs: Optional[Any] = None
    bounds: Optional[tuple[float, float, float, float]] = None
    offline: bool = False
    metadata: dict[str, Any] | None = None


@dataclass
class StatResult:
    value: float
    provenance: dict[str, Any]
    quality: str  # good | marginal | poor
    note: Optional[str] = None


class BaseAdapter(ABC):
    """One adapter per source (S2, S1, CHIRPS, ERA5, NISAR)."""

    def __init__(self, source_name: str, collection: str):
        self.source_name = source_name
        self.collection = collection

    @abstractmethod
    def fetch(self, geometry: dict, start: date, end: date) -> RasterRef:
        """Fetch raster for geometry over [start, end]. Returns offline sample if no network."""
        ...

    @abstractmethod
    def compute_statistic(self, geometry: dict, start: date, end: date) -> StatResult:
        """Compute per-plot statistic with provenance and quality."""
        ...

    @abstractmethod
    def offline_sample(self) -> RasterRef:
        """Return an offline sample raster for testing without network.

        Loads SYNTHETIC_*_sample.npy from data/samples/ when present,
        otherwise falls back to the adapter's built-in in-memory sample.
        """
        return self._load_offline_from_file(self.offline_sample_array())

    @staticmethod
    def _load_offline_from_file(array):
        """Wrap a numpy array as an offline RasterRef (SYNTHETIC / OFFLINE SAMPLE)."""
        return RasterRef(
            source="SYNTHETIC / OFFLINE SAMPLE",
            collection="offline-samples",
            acquisition_start=date.today(),
            acquisition_end=date.today(),
            array=array,
            offline=True,
            metadata={"sample": "SYNTHETIC / OFFLINE SAMPLE"},
        )

    def _samples_dir(self) -> str:
        from pathlib import Path

        return str(Path(__file__).resolve().parents[2] / "data" / "samples")

    def _load_offline_sample(self, filename: str) -> RasterRef:
        import numpy as np

        path = os.path.join(self._samples_dir(), filename)
        if os.path.exists(path):
            try:
                arr = np.load(path)
                return self._load_offline_from_file(arr)
            except Exception:
                pass
        return self._load_offline_from_file(self.offline_sample_array())

    def offline_sample_array(self) -> Any:
        """Adapter-specific in-memory sample array (fallback when no .npy)."""
        raise NotImplementedError

    def _provenance(self, version: str, acquisition_window: str, adapter: str, offline: bool = False) -> dict[str, Any]:
        prov = {
            "source": self.source_name,
            "version": version,
            "acquisition_window": acquisition_window,
            "adapter": adapter,
        }
        if offline:
            prov["sample"] = "SYNTHETIC / OFFLINE SAMPLE"
        return prov
