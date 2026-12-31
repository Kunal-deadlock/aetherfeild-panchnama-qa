"""Adapter registry and lazy loader.

ADAPTER_MODE=offline (default): offline stubs only (SYNTHETIC / OFFLINE SAMPLE).
ADAPTER_MODE=live: real adapters for sources that have one (CHIRPS v3,
Sentinel-2 L2A); each live adapter falls back to its offline stub, labelled
SYNTHETIC / OFFLINE SAMPLE with a short reason, if its fetch fails.
Sentinel-1 has a live adapter (Sentinel1CogAdapter: Planetary Computer
sentinel-1-grd COG, anonymous SAS token, pilot talukas only). ERA5-Land and
NISAR always use the offline stub.

Sentinel-2 live route (settings.S2_LIVE_ROUTE):
- ``cog`` (default): Earth Search STAC + public Sentinel-2 COG range reads
  (no account, no client credential).
- ``odata``: CDSE OData JP2 full download (CDSE username/password).
- ``statistical``: CDSE Sentinel Hub Statistical API (needs a Sentinel Hub
  OAuth client and S2_STATS_ENABLED=true; disabled by default).
"""

from __future__ import annotations

from app.deps import settings

from .base import BaseAdapter
from .chirps import ChirpsAdapter
from .chirps_live import ChirpsLiveAdapter
from .era5 import Era5LandAdapter
from .nisar import NisarAdapter
from .sentinel1 import Sentinel1Adapter
from .sentinel1_cog import Sentinel1CogAdapter
from .sentinel2 import Sentinel2Adapter
from .sentinel2_cog import Sentinel2CogAdapter
from .sentinel2_live import Sentinel2LiveAdapter
from .sentinel2_statistical import Sentinel2StatsAdapter

ADAPTER_REGISTRY: dict[str, type[BaseAdapter]] = {
    "sentinel2": Sentinel2Adapter,
    "sentinel1": Sentinel1Adapter,
    "chirps": ChirpsAdapter,
    "era5": Era5LandAdapter,
    "nisar": NisarAdapter,
}

LIVE_ADAPTER_REGISTRY: dict[str, type[BaseAdapter]] = {
    "chirps": ChirpsLiveAdapter,
    "sentinel2": Sentinel2CogAdapter,
    "sentinel1": Sentinel1CogAdapter,
}


def _live_sentinel2() -> BaseAdapter:
    route = str(getattr(settings, "S2_LIVE_ROUTE", "cog") or "cog").strip().lower()
    if route == "odata":
        return Sentinel2LiveAdapter()
    if route == "statistical":
        return Sentinel2StatsAdapter()
    return Sentinel2CogAdapter()


def get_adapter(name: str) -> BaseAdapter:
    if name not in ADAPTER_REGISTRY:
        raise ValueError(f"Unknown adapter: {name}. Available: {list(ADAPTER_REGISTRY)}")
    if settings.ADAPTER_MODE == "live" and name in LIVE_ADAPTER_REGISTRY:
        if name == "sentinel2":
            return _live_sentinel2()
        return LIVE_ADAPTER_REGISTRY[name]()
    return ADAPTER_REGISTRY[name]()
