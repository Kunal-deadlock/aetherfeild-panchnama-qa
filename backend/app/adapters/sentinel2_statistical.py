"""Sentinel-2 L2A NDVI + cloud statistics via CDSE Sentinel Hub Statistical API.

CONFIG OPTION, DISABLED BY DEFAULT (``S2_STATS_ENABLED=false``). It needs a
CDSE Sentinel Hub OAuth client (``SENTINELHUB_CLIENT_ID`` /
``SENTINELHUB_CLIENT_SECRET``). Use it only after that client exists; select it
with ``S2_LIVE_ROUTE=statistical`` and ``S2_STATS_ENABLED=true``.

Official docs read before writing this adapter (2026-12-26):
- Authentication (OAuth client required, client_credentials grant, token
  endpoint):
  https://documentation.dataspace.copernicus.eu/APIs/SentinelHub/Overview/Authentication.html
- Statistical API and examples (POST https://sh.dataspace.copernicus.eu/statistics/v1,
  request/response shape, dataMask, percentiles):
  https://documentation.dataspace.copernicus.eu/APIs/SentinelHub/Statistical.html
  https://documentation.dataspace.copernicus.eu/APIs/SentinelHub/Statistical/Examples.html
- Quotas (10,000 requests/month, 10,000 PU/month, 0.01 PU minimum per
  Statistical request): https://documentation.dataspace.copernicus.eu/Quotas.html

What it returns (same meaning as the download adapters):
- NDVI median/mean over cloud-free plot pixels (output ``ndvi``);
- cloud fraction from SCL classes 3, 8, 9, 10 (output ``cloud``, mean of a
  0/1 mask over valid pixels);
- if every pixel is cloudy, NDVI over all valid pixels (output ``ndvi_all``)
  with quality ``poor`` and a note.

Tests use fixtures and ``httpx.MockTransport`` only; no test calls the network.
On any failure (disabled, missing client, HTTP error, bad response) the offline
Sentinel-2 stub is returned, labelled SYNTHETIC / OFFLINE SAMPLE with a short
reason. Credentials and tokens are never logged, cached or put in provenance.
"""

from __future__ import annotations

import hashlib
import json
import time
from datetime import date, timedelta
from typing import Any

from app.deps import settings

from .base import BaseAdapter, RasterRef, StatResult
from .http import CachedHttpClient, cache_root
from .sentinel2 import Sentinel2Adapter


class StatisticalApiDisabled(RuntimeError):
    """S2_STATS_ENABLED is false (default)."""


class StatsCredentialsMissing(RuntimeError):
    """SENTINELHUB_CLIENT_ID or SENTINELHUB_CLIENT_SECRET is not set."""


# One request, three outputs:
# - ndvi: NDVI over cloud-free, valid pixels (dataMask 0 on cloud/nodata);
# - ndvi_all: NDVI over all valid pixels (fallback for a fully cloudy plot);
# - cloud: 1 for SCL cloud classes 3, 8, 9, 10, else 0 (mean = cloud fraction).
# Sentinel-2 L2A reflectances from Sentinel Hub are already scaled to 0..1.
EVALSCRIPT = """//VERSION=3
function setup() {
  return {
    input: [{ bands: ["B04", "B08", "SCL", "dataMask"] }],
    output: [
      { id: "ndvi", bands: 1, sampleType: "FLOAT32" },
      { id: "ndvi_all", bands: 1, sampleType: "FLOAT32" },
      { id: "cloud", bands: 1, sampleType: "FLOAT32" },
      { id: "dataMask", bands: 1 }
    ]
  };
}
function evaluatePixel(s) {
  var sum = s.B08 + s.B04;
  var valid = (s.dataMask == 1 && sum != 0) ? 1 : 0;
  var ndvi = (sum == 0) ? 0 : (s.B08 - s.B04) / sum;
  var cloudy = (s.SCL == 3 || s.SCL == 8 || s.SCL == 9 || s.SCL == 10) ? 1 : 0;
  return {
    ndvi: [ndvi],
    ndvi_all: [ndvi],
    cloud: [cloudy],
    dataMask: [s.dataMask * valid * (1 - cloudy), s.dataMask * valid, s.dataMask * valid]
  };
}
"""


def _band_stats(outputs: dict, output_id: str) -> dict | None:
    """Return the stats dict of the first band of one output (or None)."""
    output = outputs.get(output_id) or {}
    bands = output.get("bands") or {}
    if not bands:
        return None
    first = next(iter(bands.values()))
    stats = (first or {}).get("stats")
    return stats if isinstance(stats, dict) else None


def _weighted_mean(parts: list[tuple[float, float]]) -> tuple[float | None, int]:
    total_n = sum(n for _mean, n in parts if n > 0)
    total = sum(mean * n for mean, n in parts if n > 0)
    return (total / total_n, int(total_n)) if total_n > 0 else (None, 0)


def parse_statistical_response(payload: dict) -> dict[str, Any]:
    """Combine per-interval stats from a Statistical API response.

    Returns ``{"ndvi": float, "cloud_fraction": float, "valid_pixels": int,
    "intervals": int, "used": "ndvi"|"ndvi_all", "cloud_free": bool}``.
    Raises ValueError when there is no usable statistics block.
    """
    if not isinstance(payload, dict):
        raise ValueError("invalid Statistical API response")
    if payload.get("status") not in (None, "OK"):
        raise ValueError("Statistical API status is not OK")
    entries = payload.get("data") or []

    ndvi_parts: list[tuple[float, float]] = []
    ndvi_all_parts: list[tuple[float, float]] = []
    cloud_parts: list[tuple[float, float]] = []
    intervals = 0
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        outputs = entry.get("outputs") or {}
        ndvi = _band_stats(outputs, "ndvi")
        ndvi_all = _band_stats(outputs, "ndvi_all")
        cloud = _band_stats(outputs, "cloud")
        used_any = False
        for stats, target in ((ndvi, ndvi_parts), (ndvi_all, ndvi_all_parts), (cloud, cloud_parts)):
            if not stats:
                continue
            try:
                mean = float(stats.get("mean"))
                count = float(stats.get("sampleCount") or 0)
            except (TypeError, ValueError):
                continue
            if count > 0:
                target.append((mean, count))
                used_any = True
        if used_any:
            intervals += 1

    ndvi_clear, n_clear = _weighted_mean(ndvi_parts)
    ndvi_any, n_any = _weighted_mean(ndvi_all_parts)
    cloud_fraction, n_cloud = _weighted_mean(cloud_parts)
    if n_cloud == 0:
        raise ValueError("Statistical response has no cloud output")
    if n_clear > 0 and ndvi_clear is not None:
        ndvi, valid_pixels, used, cloud_free = ndvi_clear, n_clear, "ndvi", True
    elif n_any > 0 and ndvi_any is not None:
        ndvi, valid_pixels, used, cloud_free = ndvi_any, n_any, "ndvi_all", False
    else:
        raise ValueError("no valid Sentinel-2 pixels in Statistical response")
    return {
        "ndvi": float(ndvi),
        "cloud_fraction": float(cloud_fraction or 0.0),
        "valid_pixels": int(valid_pixels),
        "intervals": intervals,
        "used": used,
        "cloud_free": cloud_free,
    }


class Sentinel2StatsAdapter(BaseAdapter):
    """CDSE Sentinel Hub Statistical API adapter (disabled by default)."""

    live = True
    has_real_baseline = False
    enabled_setting = "S2_STATS_ENABLED"

    def __init__(self, http_client: CachedHttpClient | None = None):
        super().__init__("Sentinel-2 L2A", "sentinel-2-l2a")
        self.http = http_client or CachedHttpClient(cache_dir=cache_root() / "sentinel2_stats")
        self._token: str | None = None
        self._token_expiry: float = 0.0

    @staticmethod
    def _require_enabled() -> None:
        if not settings.S2_STATS_ENABLED:
            raise StatisticalApiDisabled("S2_STATS_ENABLED is false")

    @staticmethod
    def _require_credentials() -> None:
        if not (settings.SENTINELHUB_CLIENT_ID and settings.SENTINELHUB_CLIENT_SECRET):
            raise StatsCredentialsMissing("Sentinel Hub OAuth client not configured in .env")

    def _access_token(self) -> str:
        self._require_credentials()
        if self._token and time.time() < self._token_expiry:
            return self._token
        payload = self.http.post_form(
            settings.CDSE_TOKEN_URL,
            data={
                "grant_type": "client_credentials",
                "client_id": settings.SENTINELHUB_CLIENT_ID,
                "client_secret": settings.SENTINELHUB_CLIENT_SECRET,
            },
        )
        token = payload.get("access_token")
        if not token:
            raise RuntimeError("Sentinel Hub token response has no access_token")
        expires = float(payload.get("expires_in", 600))
        self._token = token
        self._token_expiry = time.time() + max(30.0, expires - 30.0)
        return token

    @staticmethod
    def build_request(geometry: dict, start: date, end: date) -> dict:
        pad = timedelta(days=settings.S2_SEARCH_PAD_DAYS)
        return {
            "input": {
                "bounds": {
                    "geometry": geometry,
                    "properties": {"crs": "http://www.opengis.net/def/crs/EPSG/0/4326"},
                },
                "data": [
                    {
                        "type": "sentinel-2-l2a",
                        "dataFilter": {"mosaickingOrder": "leastCC"},
                    }
                ],
            },
            "aggregation": {
                "timeRange": {
                    "from": f"{(start - pad).isoformat()}T00:00:00Z",
                    "to": f"{(end + pad).isoformat()}T23:59:59Z",
                },
                "aggregationInterval": {"of": "P1D"},
                "evalscript": EVALSCRIPT,
                "resx": 10,
                "resy": 10,
            },
            "calculations": {"default": {"statistics": {"default": {}}}},
        }

    def fetch(self, geometry: dict, start: date, end: date) -> RasterRef:
        """The Statistical API returns statistics only, not a raster."""
        raise NotImplementedError("Statistical API returns statistics only; use compute_statistic")

    def compute_statistic(self, geometry: dict, start: date, end: date) -> StatResult:
        try:
            self._require_enabled()
            self._require_credentials()
            body = self.build_request(geometry, start, end)
            cache_key = "sh-stats-v1:" + hashlib.sha256(json.dumps(body, sort_keys=True).encode("utf-8")).hexdigest()
            url = f"{settings.SENTINELHUB_BASE_URL.rstrip('/')}/statistics/v1"
            payload = self.http.post_json(
                url,
                json_body=body,
                headers=lambda: {
                    "Authorization": f"Bearer {self._access_token()}",
                    "Accept": "application/json",
                },
                cache_key=cache_key,
                ttl_seconds=settings.CACHE_TTL_SECONDS,
            )
            parsed = parse_statistical_response(payload)
            cloud_fraction = parsed["cloud_fraction"]
            ndvi = parsed["ndvi"]
            quality = "good" if cloud_fraction <= 0.2 else ("marginal" if cloud_fraction <= 0.5 else "poor")
            note_extra = ""
            if not parsed["cloud_free"]:
                quality = "poor"
                note_extra = "; no cloud-free pixels"
            prov = self._provenance(
                version="Sentinel Hub Statistical API (CDSE)",
                acquisition_window=f"{start.isoformat()} to {end.isoformat()} (+/- {settings.S2_SEARCH_PAD_DAYS} days)",
                adapter="sentinel2-statistical",
                offline=False,
            )
            prov.update(
                {
                    "dataset": "Sentinel-2 L2A (Statistical API, NDVI + SCL cloud mask)",
                    "unit": "NDVI (unitless)",
                    "licence": "Copernicus Sentinel data, free and open (attribution required)",
                    "endpoint": url,
                    "route": "cdse-statistical-api",
                    "intervals": parsed["intervals"],
                    "cloud_free_pixels": parsed["valid_pixels"] if parsed["cloud_free"] else 0,
                    "used_ndvi_output": parsed["used"],
                }
            )
            note = (
                f"cloud_fraction={cloud_fraction:.3f}; intervals={parsed['intervals']}; "
                f"valid_pixels={parsed['valid_pixels']}{note_extra}"
            )
            return StatResult(value=round(float(ndvi), 4), provenance=prov, quality=quality, note=note)
        except Exception as exc:  # noqa: BLE001 - fall back with a short, safe reason
            return self._fallback(geometry, start, end, exc)

    @staticmethod
    def _safe_reason(exc: Exception) -> str:
        status = getattr(exc, "status_code", None)
        name = type(exc).__name__
        return f"{name} HTTP {status}" if status else name

    def _fallback(self, geometry: dict, start: date, end: date, exc: Exception) -> StatResult:
        reason = self._safe_reason(exc)
        stub = Sentinel2Adapter()
        res = stub.compute_statistic(geometry, start, end)
        prov = dict(res.provenance)
        prov["live_fallback_reason"] = reason
        note = (
            res.note or ""
        ) + f"; live Sentinel-2 Statistical API fetch failed ({reason}); using SYNTHETIC / OFFLINE SAMPLE fallback"
        return StatResult(value=res.value, provenance=prov, quality="poor", note=note)

    def compute_baseline_ndvi(self) -> float:
        """No real NDVI climatology through this adapter yet (offline baseline)."""
        return Sentinel2Adapter().compute_baseline_ndvi()

    def offline_sample(self) -> RasterRef:
        return Sentinel2Adapter().offline_sample()

    def offline_sample_array(self) -> Any:
        return Sentinel2Adapter().offline_sample_array()
