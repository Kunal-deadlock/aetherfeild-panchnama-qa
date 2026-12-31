"""Sentinel-1 GRD live adapter — COG range reads via Planetary Computer (no account).

Pilot-only SAR context route for the two pilot talukas. Route: search the Microsoft
Planetary Computer STAC API (collection ``sentinel-1-grd``, anonymous), get an
anonymous Shared Access Signature (SAS) token for the ``sentinel1euwest/s1-grd``
container, and read ONLY the plot window from the VV and VH COG assets, plus
the calibration and noise XML annotations. No account and no API key are
needed. The token is minted once and reused until its expiry.

Official sources (checked 2026-12-29):
- Planetary Computer SAS tokens (anonymous, token lifetime from msft:expiry):
  https://planetarycomputer.microsoft.com/docs/concepts/sas/
- Collection / dataset:
  https://planetarycomputer.microsoft.com/dataset/sentinel-1-grd
  STAC: https://planetarycomputer.microsoft.com/api/stac/v1/collections/sentinel-1-grd
- Calibration and noise formula (ESA Sentinel-1 Product Specification,
  S1-RS-MDA-52-7441, section 6.3.2/6.3.3):
  sigma0 = (DN^2 - noiseRangeLut * noiseAzimuthLut) / sigmaNoughtLut^2
  and dB = 10 * log10(sigma0).
  https://sentinels.copernicus.eu/documents/247904/1877131/Sentinel-1-Product-Specification.pdf
- Noise-floor reliability rule: ESA SentiWiki S1 Mission, Performance (NESZ
  -22 dB or better): https://sentiwiki.copernicus.eu/web/s1-mission
The floor at the pixel is the larger of the documented NESZ (-22 dB) and the
calibrated noise LUT at that pixel (noiseRangeLut * noiseAzimuthLut /
sigmaNoughtLut^2, in dB). Values at or near that floor (within a 3 dB guard
band, a pilot default and not an ESA figure; noise power doubles in 3 dB) are
UNRELIABLE, never a loss signal.
- Licence: Copernicus Sentinel data, free and open (attribution required),
  Sentinel Data Legal Notice.

Method: point plots use a 5x5 pixel (50 m) neighbourhood around the point;
sigma0 is computed per pixel in linear power, the documented speckle step is
the median of the valid linear sigma0 pixels in that neighbourhood, then
converted to dB. GRD is ellipsoid-projected: no terrain correction. VV is the
primary value; both VV and VH are reported as context. Without a SAR baseline,
absolute sigma0 never produces a stress value. If VV is at or near the noise
floor the SAR value is UNRELIABLE (never a loss signal).

Caching: each plot result is saved as JSON (key = item window + geometry hash,
TTL CACHE_TTL_SECONDS); XML annotations are cached per item. On any failure
the offline Sentinel-1 stub is returned, labelled SYNTHETIC / OFFLINE SAMPLE
with a short reason (failed read = missing evidence, never zero).
"""

from __future__ import annotations

import hashlib
import json
import math
import time
import xml.etree.ElementTree as ET
from datetime import date, datetime
from pathlib import Path
from typing import Any

import numpy as np

from app.deps import settings

from .base import BaseAdapter, RasterRef, StatResult
from .geo import geometry_bounds
from .http import cache_root
from .sentinel1 import Sentinel1Adapter

try:  # pragma: no cover - GIS wheels may be absent
    import rasterio  # type: ignore
    from rasterio.windows import Window  # type: ignore

    HAS_RASTERIO = True
except Exception:  # pragma: no cover
    rasterio = None  # type: ignore
    HAS_RASTERIO = False

COLLECTION = "sentinel-1-grd"
POLS = ("vv", "vh")

# Pilot talukas only (same bboxes as the S2 pilot baseline).
PILOT_TALUKA_BBOXES = {
    "taluka_A_43QDA": (74.45, 18.40, 74.75, 18.70),
    "taluka_B_43QEA": (75.05, 18.40, 75.35, 18.70),
}

# Anonymous SAS token cache shared by all adapter instances in this process.
_SAS_CACHE: dict[str, Any] = {"token": None, "expiry": 0.0}


def reset_sas_cache() -> None:
    _SAS_CACHE["token"] = None
    _SAS_CACHE["expiry"] = 0.0


def in_pilot_taluka(geometry: dict) -> bool:
    """True when the geometry lies inside one of the two pilot taluka boxes."""
    minx, miny, maxx, maxy = geometry_bounds(geometry)
    for b in PILOT_TALUKA_BBOXES.values():
        if b[0] <= minx and maxx <= b[2] and b[1] <= miny and maxy <= b[3]:
            return True
    return False


# ----------------------------------------------------------------- XML parsing
def parse_calibration_xml(raw: bytes | str) -> list[dict]:
    """Parse ESA calibration XML into [{line, pixel, sigmaNought}] sorted by line."""
    root = ET.fromstring(raw)
    vecs: list[dict] = []
    cal_list = root.find("calibrationVectorList")
    for v in list(cal_list) if cal_list is not None else []:
        vecs.append(
            {
                "line": float(v.findtext("line")),
                "pixel": np.array([float(x) for x in (v.findtext("pixel") or "").split()]),
                "sigma": np.array([float(x) for x in (v.findtext("sigmaNought") or "").split()]),
            }
        )
    vecs.sort(key=lambda x: x["line"])
    return vecs


def parse_noise_xml(raw: bytes | str) -> dict:
    """Parse ESA noise XML into range vectors and azimuth vectors."""
    root = ET.fromstring(raw)
    rng: list[dict] = []
    rng_list = root.find("noiseRangeVectorList")
    for v in list(rng_list) if rng_list is not None else []:
        rng.append(
            {
                "line": float(v.findtext("line")),
                "pixel": np.array([float(x) for x in (v.findtext("pixel") or "").split()]),
                "lut": np.array([float(x) for x in (v.findtext("noiseRangeLut") or "").split()]),
            }
        )
    rng.sort(key=lambda x: x["line"])
    az: list[dict] = []
    az_list = root.find("noiseAzimuthVectorList")
    for v in list(az_list) if az_list is not None else []:
        az.append(
            {
                "first_line": int(v.findtext("firstAzimuthLine") or 0),
                "last_line": int(v.findtext("lastAzimuthLine") or 0),
                "first_pix": int(v.findtext("firstRangeSample") or 0),
                "last_pix": int(v.findtext("lastRangeSample") or 0),
                "line": np.array([float(x) for x in (v.findtext("line") or "").split()]),
                "lut": np.array([float(x) for x in (v.findtext("noiseAzimuthLut") or "").split()]),
            }
        )
    return {"range": rng, "azimuth": az}


def _nearest(vecs: list[dict], line: float) -> dict:
    return min(vecs, key=lambda x: abs(x["line"] - line))


def assess_noise_floor(
    sigma_db: float | None,
    nesz_lut_db: float | None,
    nesz_documented_db: float | None = None,
    margin_db: float | None = None,
) -> dict:
    """Apply the noise-floor reliability rule to one polarisation.

    floor_db = max(documented NESZ (-22 dB), calibrated LUT NESZ at the pixel).
    threshold_db = floor_db + guard band (3 dB pilot default, not an ESA figure;
    noise power doubles in 3 dB).
    A value at or below the threshold is near/below the noise floor: UNRELIABLE.
    """
    doc = float(settings.S1_NESZ_DB if nesz_documented_db is None else nesz_documented_db)
    margin = float(settings.S1_NOISE_FLOOR_MARGIN_DB if margin_db is None else margin_db)
    lut = None if nesz_lut_db is None else float(nesz_lut_db)
    floor = max(doc, lut) if lut is not None else doc
    threshold = floor + margin
    reliable = bool(sigma_db is not None and float(sigma_db) > threshold)
    return {
        "sigma_db": None if sigma_db is None else float(sigma_db),
        "nesz_documented_db": doc,
        "nesz_lut_db": lut,
        "noise_floor_db": round(floor, 2),
        "margin_db": margin,
        "margin_source": "pilot default (not an ESA figure)",
        "threshold_db": round(threshold, 2),
        "reliable": reliable,
    }


def calibrate_sigma0(
    dn: np.ndarray,
    rows: np.ndarray,
    cols: np.ndarray,
    cal_vecs: list[dict],
    noise: dict,
) -> dict:
    """Convert GRD amplitude DN to sigma0 (linear and dB) for a pixel block.

    Formula (ESA S1 Product Specification 6.3.2/6.3.3):
      sigma0 = (DN^2 - noiseRangeLut * noiseAzimuthLut) / sigmaNoughtLut^2
    LUTs: nearest calibration/noise range vector in azimuth (line), linear
    interpolation in range (pixel); azimuth LUT interpolated by line.
    Returns median of valid linear sigma0 pixels, then dB (speckle step).
    """
    dn = np.asarray(dn, dtype=np.float64)
    rows = np.asarray(rows, dtype=np.float64)
    cols = np.asarray(cols, dtype=np.float64)
    if dn.shape != rows.shape or dn.shape != cols.shape:
        raise ValueError("DN and pixel coordinates differ in shape")
    center_line = float(np.median(rows))
    center_col = float(np.median(cols))
    cal = _nearest(cal_vecs, center_line)
    if cal["pixel"].size == 0 or cal["sigma"].size != cal["pixel"].size:
        raise ValueError("empty calibration LUT")
    A = np.interp(cols.ravel(), cal["pixel"], cal["sigma"]).reshape(dn.shape)
    if noise["range"]:
        nr = _nearest(noise["range"], center_line)
        n_range = np.interp(cols.ravel(), nr["pixel"], nr["lut"]).reshape(dn.shape)
    else:
        n_range = np.zeros_like(dn)
    n_az = np.ones_like(dn)
    for v in noise["azimuth"]:
        if (
            v["first_line"] <= center_line <= v["last_line"]
            and v["first_pix"] <= center_col <= v["last_pix"]
            and v["line"].size
            and v["line"].size == v["lut"].size
        ):
            n_az = np.interp(rows.ravel(), v["line"], v["lut"]).reshape(dn.shape)
            break
    noise_power = n_range * n_az
    A2 = A * A
    with np.errstate(divide="ignore", invalid="ignore"):
        sigma_lin = (dn * dn - noise_power) / A2
    good = np.isfinite(sigma_lin) & (dn > 0) & (sigma_lin > 0) & (A2 > 0)
    valid_pixels = int(good.sum())
    # Calibrated noise-equivalent sigma0 (NESZ) at each pixel: thermal noise
    # power from the noise LUT divided by the calibration gain squared.
    with np.errstate(divide="ignore", invalid="ignore"):
        nesz_lin = noise_power / A2
    noise_good = np.isfinite(nesz_lin) & (nesz_lin > 0) & (A2 > 0)
    noise_floor_lut_db = None
    if bool(noise_good.any()):
        noise_floor_lut_db = round(10.0 * math.log10(float(np.median(nesz_lin[noise_good]))), 2)
    out = {
        "valid_pixels": valid_pixels,
        "total_pixels": int(dn.size),
        "sigma_lin": None,
        "sigma_db": None,
        "noise_floor_lut_db": noise_floor_lut_db,
        "calibration_line": cal["line"],
        "calibration_source": "sigmaNought LUT + noiseRangeLut * noiseAzimuthLut",
    }
    if valid_pixels == 0:
        return out
    med_lin = float(np.median(sigma_lin[good]))
    out["sigma_lin"] = med_lin
    out["sigma_db"] = round(10.0 * math.log10(med_lin), 2)
    return out


# --------------------------------------------------------- GCP geolocation
def lonlat_to_pixel(gcps: list, lon: float, lat: float) -> tuple[float, float]:
    """Invert the GRD GCP grid (bilinear cell + Newton) to (row, col)."""
    if not gcps:
        raise ValueError("no GCPs in COG")
    rows = sorted(set(g.row for g in gcps))
    cols = sorted(set(g.col for g in gcps))
    grid = {(g.row, g.col): (g.x, g.y) for g in gcps}

    def _solve(cell):
        (r0, r1, c0, c1) = cell
        p00, p01 = grid[(r0, c0)], grid[(r0, c1)]
        p10, p11 = grid[(r1, c0)], grid[(r1, c1)]
        s, t = 0.5, 0.5
        for _ in range(25):
            x00 = p00[0] + s * (p01[0] - p00[0])
            x01 = p10[0] + s * (p11[0] - p10[0])
            x = x00 + t * (x01 - x00)
            y00 = p00[1] + s * (p01[1] - p00[1])
            y01 = p10[1] + s * (p11[1] - p10[1])
            y = y00 + t * (y01 - y00)
            fx, fy = x - lon, y - lat
            if abs(fx) < 1e-11 and abs(fy) < 1e-11:
                break
            dxds = (1 - t) * (p01[0] - p00[0]) + t * (p11[0] - p10[0])
            dxdt = x01 - x00
            dyds = (1 - t) * (p01[1] - p00[1]) + t * (p11[1] - p10[1])
            dydt = y01 - y00
            det = dxds * dydt - dxdt * dyds
            if abs(det) < 1e-18:
                break
            s -= (fx * dydt - fy * dxdt) / det
            t -= (dxds * fy - dyds * fx) / det
        return r0 + t * (r1 - r0), c0 + s * (c1 - c0)

    fallback: tuple[float, float] | None = None
    for i in range(len(rows) - 1):
        for j in range(len(cols) - 1):
            cell = (rows[i], rows[i + 1], cols[j], cols[j + 1])
            pts = [
                grid[(cell[0], cell[2])],
                grid[(cell[0], cell[3])],
                grid[(cell[1], cell[2])],
                grid[(cell[1], cell[3])],
            ]
            lons = [p[0] for p in pts]
            lats = [p[1] for p in pts]
            if min(lons) <= lon <= max(lons) and min(lats) <= lat <= max(lats):
                return _solve(cell)
            if fallback is None:
                cx = sum(lons) / 4.0 - lon
                cy = sum(lats) / 4.0 - lat
                if abs(cx) < 0.05 and abs(cy) < 0.05:
                    fallback = _solve(cell)
    if fallback is not None:
        return fallback
    raise ValueError("plot point outside Sentinel-1 scene GCP grid")


class Sentinel1CogAdapter(BaseAdapter):
    live = True

    def __init__(self, cache_dir: Path | str | None = None):
        super().__init__("Sentinel-1 GRD", COLLECTION)
        self.cache_dir = Path(cache_dir) if cache_dir is not None else (cache_root() / "sentinel1_cog")
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        (self.cache_dir / "xml").mkdir(parents=True, exist_ok=True)
        (self.cache_dir / "results").mkdir(parents=True, exist_ok=True)
        # Reuse the shared cached HTTP client helper (STAC + retry/throttle).
        from .http import CachedHttpClient

        self.http = CachedHttpClient(cache_dir=self.cache_dir / "http")
        self.cache_hits = 0
        self.cache_misses = 0
        self.network_bytes = 0
        self.token_mints = 0
        self.last_read: dict[str, Any] = {}

    # ------------------------------------------------------------------ token
    def sas_token(self) -> str:
        """Anonymous SAS token, minted once and reused until its expiry."""
        now = time.time()
        cached = _SAS_CACHE.get("token")
        if cached and now < float(_SAS_CACHE.get("expiry", 0.0)) - 60.0:
            return cached
        resp = self.http._request("GET", settings.S1_PC_SAS_URL)
        self.network_bytes += len(resp.content)
        data = resp.json()
        token = str(data.get("token") or "")
        if not token:
            raise ValueError("no SAS token in Planetary Computer response")
        expiry_raw = str(data.get("msft:expiry") or "")
        try:
            expiry = datetime.fromisoformat(expiry_raw.replace("Z", "+00:00")).timestamp()
        except ValueError:
            expiry = now + 3600.0
        _SAS_CACHE["token"] = token
        _SAS_CACHE["expiry"] = expiry
        self.token_mints += 1
        return token

    @staticmethod
    def _signed(href: str, token: str) -> str:
        return href + ("&" if "?" in href else "?") + token

    # -------------------------------------------------------------- STAC query
    def search_items(self, geometry: dict, start: date, end: date) -> list[dict]:
        b = [float(v) for v in geometry_bounds(geometry)]
        if b[2] - b[0] < 1e-6:
            b[0] -= 0.01
            b[2] += 0.01
        if b[3] - b[1] < 1e-6:
            b[1] -= 0.01
            b[3] += 0.01
        body = {
            "collections": [settings.S1_PC_COLLECTION],
            "bbox": [round(v, 4) for v in b],
            "datetime": f"{start.isoformat()}T00:00:00Z/{end.isoformat()}T23:59:59Z",
            "limit": 100,
        }
        cache_key = "pc-s1-stac:" + hashlib.sha256(json.dumps(body, sort_keys=True).encode("utf-8")).hexdigest()
        data = self.http.post_json(
            f"{settings.S1_PC_STAC_URL.rstrip('/')}/search",
            json_body=body,
            cache_key=cache_key,
            ttl_seconds=settings.STAC_CACHE_TTL_SECONDS,
        )
        return list((data or {}).get("features") or [])

    @staticmethod
    def usable_item(item: dict) -> bool:
        props = item.get("properties") or {}
        assets = item.get("assets") or {}
        if props.get("sar:instrument_mode") not in (None, "IW"):
            return False
        need = ["vv", "vh", "schema-calibration-vv", "schema-calibration-vh", "schema-noise-vv", "schema-noise-vh"]
        return all(assets.get(k, {}).get("href") for k in need)

    @classmethod
    def pick_scene(cls, items: list[dict], end: date) -> dict | None:
        """Usable GRD item dated on or before ``end``; latest date (nearest) wins."""
        usable = []
        for it in items:
            dt = str((it.get("properties") or {}).get("datetime") or "")
            if not dt or dt[:10] > end.isoformat():
                continue
            if cls.usable_item(it):
                usable.append((dt, it))
        if not usable:
            return None
        usable.sort(key=lambda x: x[0], reverse=True)
        return usable[0][1]

    # ------------------------------------------------------------- annotations
    def _fetch_xml(self, item_id: str, asset_key: str, href: str, token: str) -> bytes:
        key = hashlib.sha256(f"s1-xml-v1:{item_id}:{asset_key}".encode("utf-8")).hexdigest()[:40]
        path = self.cache_dir / "xml" / f"{key}.xml"
        if path.exists():
            try:
                if (time.time() - path.stat().st_mtime) <= float(settings.CACHE_TTL_SECONDS):
                    return path.read_bytes()
            except OSError:
                pass
        resp = self.http._request("GET", self._signed(href, token))
        body = resp.content
        self.network_bytes += len(body)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_bytes(body)
        tmp.replace(path)
        return body

    # ------------------------------------------------------------- result cache
    def _result_key(self, geometry: dict, start: date, end: date) -> str:
        canon = json.dumps(geometry, sort_keys=True, separators=(",", ":"))
        gh = hashlib.sha256(canon.encode("utf-8")).hexdigest()[:32]
        # v2: noise-floor reliability rule replaces the old -26..0 dB range.
        return f"s1-result-v2:{gh}:{start.isoformat()}:{end.isoformat()}"

    def _cache_load(self, key: str) -> StatResult | None:
        path = self.cache_dir / "results" / (hashlib.sha256(key.encode()).hexdigest()[:40] + ".json")
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if float(settings.CACHE_TTL_SECONDS) > 0 and (
                time.time() - float(data.get("fetched_at", 0.0)) > float(settings.CACHE_TTL_SECONDS)
            ):
                return None
            return StatResult(
                value=data["value"],
                provenance=data["provenance"],
                quality=data["quality"],
                note=data.get("note"),
            )
        except Exception:
            return None

    def _cache_save(self, key: str, res: StatResult) -> None:
        path = self.cache_dir / "results" / (hashlib.sha256(key.encode()).hexdigest()[:40] + ".json")
        tmp = path.with_name(path.name + ".tmp")
        data = {
            "fetched_at": time.time(),
            "value": res.value,
            "provenance": res.provenance,
            "quality": res.quality,
            "note": res.note,
        }
        try:
            tmp.write_text(json.dumps(data), encoding="utf-8")
            tmp.replace(path)
        except Exception:
            try:
                tmp.unlink(missing_ok=True)
            except Exception:
                pass

    # -------------------------------------------------------------- COG reads
    def _window_for(self, geometry: dict, gcps: list, width: int, height: int) -> Window:
        radius = max(1, (int(settings.S1_SPECKLE_WINDOW) - 1) // 2)
        if geometry.get("type") == "Point":
            lon, lat = float(geometry["coordinates"][0]), float(geometry["coordinates"][1])
            rr, cc = lonlat_to_pixel(gcps, lon, lat)
            row, col = int(round(rr)), int(round(cc))
            if not (0 <= row < height and 0 <= col < width):
                raise ValueError("plot outside Sentinel-1 scene")
            r0, c0 = max(0, row - radius), max(0, col - radius)
            r1, c1 = min(height - 1, row + radius), min(width - 1, col + radius)
            return Window(c0, r0, c1 - c0 + 1, r1 - r0 + 1)
        if geometry.get("type") == "Polygon":
            ring = geometry["coordinates"][0]
            rc = [lonlat_to_pixel(gcps, float(p[0]), float(p[1])) for p in ring]
            rr = [p[0] for p in rc]
            cc = [p[1] for p in rc]
            r0 = max(0, int(math.floor(min(rr))) - radius)
            r1 = min(height - 1, int(math.ceil(max(rr))) + radius)
            c0 = max(0, int(math.floor(min(cc))) - radius)
            c1 = min(width - 1, int(math.ceil(max(cc))) + radius)
            if r1 - r0 > 128 or c1 - c0 > 128:
                raise ValueError("plot polygon window too large for SAR pilot")
            return Window(c0, r0, c1 - c0 + 1, r1 - r0 + 1)
        raise ValueError("unsupported geometry type")

    def _read_window(self, item: dict, pol: str, geometry: dict, token: str) -> dict:
        href = ((item.get("assets") or {}).get(pol) or {}).get("href")
        if not href:
            raise ValueError(f"STAC item has no {pol} asset")
        if not HAS_RASTERIO:
            raise RuntimeError("rasterio is required for the live Sentinel-1 COG adapter")
        url = self._signed(str(href), token)
        env = rasterio.Env(
            GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR",
            GDAL_HTTP_MULTIRANGE="YES",
            GDAL_HTTP_MAX_RETRY="3",
            GDAL_HTTP_RETRY_DELAY="1",
        )
        t0 = time.time()
        with env:
            with rasterio.open(url) as ds:
                gcps, crs = ds.gcps
                if not gcps:
                    raise ValueError("Sentinel-1 COG has no GCP geolocation")
                win = self._window_for(geometry, gcps, ds.width, ds.height)
                dn = ds.read(1, window=win)
        row0, col0 = int(win.row_off), int(win.col_off)
        rows = np.arange(row0, row0 + dn.shape[0])[:, None] * np.ones((1, dn.shape[1]))
        cols = np.ones((dn.shape[0], 1)) * np.arange(col0, col0 + dn.shape[1])[None, :]
        self.last_read[pol] = {"seconds": round(time.time() - t0, 2), "shape": list(dn.shape)}
        return {"dn": dn, "rows": rows, "cols": cols, "row": row0, "col": col0}

    # ---------------------------------------------------------------- analysis
    def _analyse(self, item: dict, geometry: dict, token: str) -> StatResult:
        props = item.get("properties") or {}
        item_id = str(item.get("id") or "unknown")
        assets = item.get("assets") or {}
        results: dict[str, dict] = {}
        for pol in POLS:
            cal_raw = self._fetch_xml(
                item_id, f"schema-calibration-{pol}", str(assets[f"schema-calibration-{pol}"]["href"]), token
            )
            noise_raw = self._fetch_xml(
                item_id, f"schema-noise-{pol}", str(assets[f"schema-noise-{pol}"]["href"]), token
            )
            cal = parse_calibration_xml(cal_raw)
            noise = parse_noise_xml(noise_raw)
            win = self._read_window(item, pol, geometry, token)
            res = calibrate_sigma0(win["dn"], win["rows"], win["cols"], cal, noise)
            results[pol] = res

        vv_db, vh_db = results["vv"]["sigma_db"], results["vh"]["sigma_db"]
        vv_check = assess_noise_floor(vv_db, results["vv"].get("noise_floor_lut_db"))
        vh_check = assess_noise_floor(vh_db, results["vh"].get("noise_floor_lut_db"))
        vv_valid = bool(vv_check["reliable"])
        vh_valid = bool(vh_check["reliable"])
        sar_valid = bool(vv_valid)
        dt = str(props.get("datetime") or "")
        prov = self._provenance(
            version="Sentinel-1 Level-1 GRD (COG)",
            acquisition_window=dt,
            adapter="sentinel1-cog",
            offline=False,
        )
        prov.update(
            {
                "dataset": "Sentinel-1 GRD IW dual-pol VV/VH COG (Planetary Computer)",
                "item_id": item_id,
                "platform": props.get("platform"),
                "acquisition_date": dt[:10] if dt else None,
                "orbit_state": props.get("sat:orbit_state"),
                "relative_orbit": props.get("sat:relative_orbit"),
                "polarisation": "VV (primary), VH",
                "vv_db": vv_db,
                "vh_db": vh_db,
                "vv_valid": bool(vv_valid),
                "vh_valid": bool(vh_valid),
                "vv_reliable": bool(vv_valid),
                "vh_reliable": bool(vh_valid),
                "sar_valid": sar_valid,
                "nesz_documented_db": float(settings.S1_NESZ_DB),
                "noise_floor_margin_db": float(settings.S1_NOISE_FLOOR_MARGIN_DB),
                "noise_floor_margin_source": (
                    "pilot default (not an ESA figure): 3 dB guard band, noise power doubles in 3 dB"
                ),
                "noise_floor_rule": (
                    "UNRELIABLE when sigma0_db <= max(documented NESZ, calibrated noise "
                    "LUT at pixel) + pilot-default 3 dB guard band (not an ESA figure); "
                    "near or below the noise floor is never a loss signal"
                ),
                "validity_source": (
                    "ESA SentiWiki S1 Mission, Performance: NESZ -22 dB or better "
                    "(https://sentiwiki.copernicus.eu/web/s1-mission); calibrated noise "
                    "LUT at the pixel (noiseRangeLut * noiseAzimuthLut / sigmaNoughtLut^2)"
                ),
                "vv_noise_floor_lut_db": vv_check["nesz_lut_db"],
                "vv_noise_floor_db": vv_check["noise_floor_db"],
                "vv_reliability_threshold_db": vv_check["threshold_db"],
                "vh_noise_floor_lut_db": vh_check["nesz_lut_db"],
                "vh_noise_floor_db": vh_check["noise_floor_db"],
                "vh_reliability_threshold_db": vh_check["threshold_db"],
                "calibration_applied": True,
                "calibration_formula": (
                    "sigma0 = (DN^2 - noiseRangeLut * noiseAzimuthLut) / sigmaNoughtLut^2; dB = 10*log10(sigma0)"
                ),
                "noise_removed": True,
                "calibration_source": "ESA calibration + noise XML (Planetary Computer assets)",
                "terrain_correction": False,
                "speckle_step": (
                    f"{int(settings.S1_SPECKLE_WINDOW)}x{int(settings.S1_SPECKLE_WINDOW)} "
                    "neighbourhood median of valid linear sigma0, then dB"
                ),
                "vv_pixels": [results["vv"]["valid_pixels"], results["vv"]["total_pixels"]],
                "vh_pixels": [results["vh"]["valid_pixels"], results["vh"]["total_pixels"]],
                "calibration_line_vv": results["vv"]["calibration_line"],
                "calibration_line_vh": results["vh"]["calibration_line"],
                "route": "planetary-computer-cog",
                "stac_url": (
                    f"{settings.S1_PC_STAC_URL.rstrip('/')}/collections/{settings.S1_PC_COLLECTION}/items/{item_id}"
                ),
                "licence": "Copernicus Sentinel data, free and open (attribution required)",
                "weaker_source": True,
                "baseline_status": "NO SAR BASELINE — absolute sigma0 is context only, not scored",
            }
        )

        if not sar_valid:
            note = (
                f"sigma0 VV={vv_db} dB, VH={vh_db} dB; UNRELIABLE: near or below the "
                f"noise floor (VV threshold {vv_check['threshold_db']:.2f} dB = max("
                f"documented NESZ {vv_check['nesz_documented_db']:g} dB, calibrated LUT "
                f"{vv_check['nesz_lut_db']} dB) + {vv_check['margin_db']:g} dB pilot-default "
                "guard (not an ESA figure)): INVALID, never a loss signal"
            )
            return StatResult(
                value=float(vv_db) if vv_db is not None else 0.0,
                provenance=prov,
                quality="poor",
                note=note,
            )
        note = (
            f"sigma0 VV={vv_db:.2f} dB, VH={vh_db:.2f} dB; reliable above noise-floor "
            f"threshold VV>{vv_check['threshold_db']:.2f} dB; weaker source: SAR context "
            "only, no SAR baseline yet; absolute sigma0 not scored"
            + (
                ""
                if vh_valid
                else f"; VH UNRELIABLE near/below noise floor (threshold {vh_check['threshold_db']:.2f} dB), VV used"
            )
        )
        return StatResult(value=float(vv_db), provenance=prov, quality="marginal", note=note)

    # ------------------------------------------------------------------ fetch
    def offline_sample(self) -> RasterRef:
        """Labelled SYNTHETIC / OFFLINE SAMPLE fallback (never real evidence)."""
        return Sentinel1Adapter().offline_sample()

    def fetch(self, geometry: dict, start: date, end: date) -> RasterRef:
        items = self.search_items(geometry, start, end)
        item = self.pick_scene(items, end)
        if item is None:
            raise ValueError("no Sentinel-1 GRD scene on or before the end date")
        return RasterRef(
            source=self.source_name,
            collection=self.collection,
            acquisition_start=start,
            acquisition_end=end,
            array=None,
            offline=False,
            metadata={"item": item},
        )

    def compute_statistic(self, geometry: dict, start: date, end: date) -> StatResult:
        self.cache_hits = 0
        self.cache_misses = 0
        self.network_bytes = 0
        self.token_mints = 0
        self.last_read = {}
        try:
            if not in_pilot_taluka(geometry):
                raise ValueError("outside pilot talukas (Sentinel-1 pilot only)")
            key = self._result_key(geometry, start, end)
            cached = self._cache_load(key)
            if cached is not None:
                self.cache_hits += 1
                return cached
            self.cache_misses += 1
            if not HAS_RASTERIO:
                raise RuntimeError("rasterio is required for the live Sentinel-1 COG adapter")
            items = self.search_items(geometry, start, end)
            item = self.pick_scene(items, end)
            if item is None:
                raise ValueError("no Sentinel-1 GRD scene on or before the end date")
            token = self.sas_token()
            res = self._analyse(item, geometry, token)
            self._cache_save(key, res)
            return res
        except Exception as exc:  # noqa: BLE001
            return self._fallback(geometry, start, end, exc)

    # --------------------------------------------------------------- fallback
    @staticmethod
    def _safe_reason(exc: Exception) -> str:
        status = getattr(exc, "status_code", None)
        name = type(exc).__name__
        return f"{name} HTTP {status}" if status else name

    def _fallback(self, geometry: dict, start: date, end: date, exc: Exception) -> StatResult:
        reason = self._safe_reason(exc)
        stub = Sentinel1Adapter()
        res = stub.compute_statistic(geometry, start, end)
        prov = dict(res.provenance)
        prov["live_fallback_reason"] = reason
        prov["sar_valid"] = False
        note = (
            res.note or ""
        ) + f"; live Sentinel-1 fetch failed ({reason}); using SYNTHETIC / OFFLINE SAMPLE fallback"
        return StatResult(value=res.value, provenance=prov, quality="poor", note=note)
