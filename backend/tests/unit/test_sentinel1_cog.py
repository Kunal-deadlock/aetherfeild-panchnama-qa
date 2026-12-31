"""Unit tests for the live Sentinel-1 GRD COG adapter (Planetary Computer).

All tests use recorded fixtures in tests/fixtures/ (STAC item, trimmed real
calibration/noise XML, GCP grid, recorded 5x5 DN windows) and monkeypatched
network methods. NO test uses the network.
"""

from __future__ import annotations

import json
import time
from datetime import date
from pathlib import Path

import numpy as np
import pytest
from app.adapters import sentinel1_cog as S1
from app.adapters.base import StatResult
from rasterio.transform import GroundControlPoint

FIX = Path(__file__).resolve().parents[1] / "fixtures"


def _item():
    return json.loads((FIX / "s1_pc_stac_item.json").read_text(encoding="utf-8"))


def _window():
    return json.loads((FIX / "s1_plot_window_dn.json").read_text(encoding="utf-8"))


def _gcps():
    raw = json.loads((FIX / "s1_gcps.json").read_text(encoding="utf-8"))
    return [GroundControlPoint(row=r, col=c, x=x, y=y, z=z) for r, c, x, y, z in raw]


def _xml(pol: str, kind: str) -> bytes:
    return (FIX / f"s1_{kind}_{pol}.xml").read_bytes()


def _recorded_win(adapter, item, pol, geometry, token):
    win = _window()[pol]
    row, col = int(win["row"]), int(win["col"])
    dn = np.array(win["dn"])
    rows = np.arange(row - 2, row + 3)[:, None] * np.ones((1, 5))
    cols = np.ones((5, 1)) * np.arange(col - 2, col + 3)[None, :]
    return {"dn": dn, "rows": rows, "cols": cols, "row": row - 2, "col": col - 2}


# --------------------------------------------------------------- calibration
def test_s1_calibration_fixture_known_answer():
    """Recorded real scene: VV -11.98 dB, VH -19.87 dB (5x5 median, noise removed)."""
    win = _window()
    out = {}
    for pol in ("vv", "vh"):
        cal = S1.parse_calibration_xml(_xml(pol, "calibration"))
        noise = S1.parse_noise_xml(_xml(pol, "noise"))
        w = win[pol]
        row, col = int(w["row"]), int(w["col"])
        dn = np.array(w["dn"])
        rows = np.arange(row - 2, row + 3)[:, None] * np.ones((1, 5))
        cols = np.ones((5, 1)) * np.arange(col - 2, col + 3)[None, :]
        res = S1.calibrate_sigma0(dn, rows, cols, cal, noise)
        assert res["valid_pixels"] == 25
        out[pol] = res["sigma_db"]
    assert out["vv"] == pytest.approx(-11.98, abs=0.05)
    assert out["vh"] == pytest.approx(-19.87, abs=0.05)
    # VV (co-pol) higher than VH (cross-pol) over cropland
    assert out["vv"] > out["vh"]
    # Calibrated noise LUT at the pixel (NESZ) is returned for the rule.
    assert win_noise_db("vv") == pytest.approx(-28.23, abs=0.05)
    assert win_noise_db("vh") == pytest.approx(-27.84, abs=0.05)


def win_noise_db(pol: str) -> float:
    w = _window()[pol]
    row, col = int(w["row"]), int(w["col"])
    dn = np.array(w["dn"])
    rows = np.arange(row - 2, row + 3)[:, None] * np.ones((1, 5))
    cols = np.ones((5, 1)) * np.arange(col - 2, col + 3)[None, :]
    cal = S1.parse_calibration_xml(_xml(pol, "calibration"))
    noise = S1.parse_noise_xml(_xml(pol, "noise"))
    return S1.calibrate_sigma0(dn, rows, cols, cal, noise)["noise_floor_lut_db"]


def test_s1_lonlat_to_pixel_from_recorded_gcps():
    row, col = S1.lonlat_to_pixel(_gcps(), 74.50, 18.50)
    win = _window()["vv"]
    assert abs(row - win["row"]) < 1.0
    assert abs(col - win["col"]) < 1.0


def test_s1_noise_floor_rule_boundaries():
    """floor = max(documented NESZ -22 dB, calibrated LUT); guard = +3 dB.

    The 3 dB guard is a pilot default, not an ESA figure. Reliable requires
    sigma0_db strictly above floor + guard. There is no old upper bound of 0 dB.
    """
    # LUT -28.23 dB is better than the documented -22 dB -> floor stays -22 dB.
    a_lo = S1.assess_noise_floor(-19.01, -28.23)
    a_hi = S1.assess_noise_floor(-18.99, -28.23)
    assert a_lo["noise_floor_db"] == -22.0
    assert a_lo["threshold_db"] == -19.0
    assert a_lo["reliable"] is False  # near/below noise floor + 3 dB guard
    assert a_hi["reliable"] is True
    assert a_lo["margin_source"] == "pilot default (not an ESA figure)"
    # LUT -18 dB is worse than documented -22 dB -> LUT floor wins.
    b_lo = S1.assess_noise_floor(-16.0, -18.0)
    b_hi = S1.assess_noise_floor(-14.9, -18.0)
    assert b_lo["noise_floor_db"] == -18.0
    assert b_lo["threshold_db"] == -15.0
    assert b_lo["reliable"] is False
    assert b_hi["reliable"] is True
    # No upper 0 dB cap: strong backscatter is above the noise floor.
    assert S1.assess_noise_floor(3.4, -28.23)["reliable"] is True
    assert S1.assess_noise_floor(None, -28.23)["reliable"] is False


# ------------------------------------------------------------------- analysis
def test_s1_analyse_fixture_provenance_and_value(tmp_path, monkeypatch):
    adapter = S1.Sentinel1CogAdapter(cache_dir=tmp_path)
    item = _item()
    monkeypatch.setattr(adapter, "sas_token", lambda: "test-token")
    monkeypatch.setattr(
        adapter,
        "_fetch_xml",
        lambda item_id, key, href, tok: _xml(
            key.rsplit("-", 1)[-1], "calibration" if "calibration" in key else "noise"
        ),
    )
    monkeypatch.setattr(
        adapter, "_read_window", lambda item_, pol, geom, tok: _recorded_win(adapter, item_, pol, geom, tok)
    )
    geometry = {"type": "Point", "coordinates": [74.50, 18.50]}
    res = adapter._analyse(item, geometry, "test-token")
    assert res.value == pytest.approx(-11.98, abs=0.05)
    prov = res.provenance
    assert prov["item_id"] == item["id"]
    assert prov["acquisition_date"] == "2026-09-01"
    assert prov["orbit_state"] == "descending"
    assert prov["platform"] == "sentinel-1d"
    assert prov["vv_db"] == pytest.approx(-11.98, abs=0.05)
    assert prov["vh_db"] == pytest.approx(-19.87, abs=0.05)
    assert prov["sar_valid"] is True
    assert prov["vv_reliable"] is True
    assert prov["calibration_applied"] is True
    assert prov["noise_removed"] is True
    assert prov["terrain_correction"] is False
    assert prov["nesz_documented_db"] == -22.0
    assert prov["noise_floor_margin_db"] == 3.0
    assert "pilot default" in prov["noise_floor_margin_source"]
    assert "not an ESA figure" in prov["noise_floor_margin_source"]
    assert "pilot-default" in prov["noise_floor_rule"]
    assert "not an ESA figure" in prov["noise_floor_rule"]
    assert prov["vv_noise_floor_lut_db"] == pytest.approx(-28.23, abs=0.05)
    assert prov["vv_noise_floor_db"] == -22.0  # documented NESZ is the larger floor
    assert prov["vv_reliability_threshold_db"] == -19.0
    assert prov["vh_noise_floor_lut_db"] == pytest.approx(-27.84, abs=0.05)
    # VH -19.87 dB is within the 3 dB guard above -22 dB -> unreliable, VV used.
    assert prov["vh_valid"] is False and prov["vh_reliable"] is False
    assert "UNRELIABLE" in (res.note or "")
    assert "valid_range_db" not in prov
    assert "ESA SentiWiki" in prov["validity_source"]
    assert "NESZ -22 dB or better" in prov["validity_source"]
    assert "noise floor" in prov["noise_floor_rule"]
    assert prov["weaker_source"] is True
    assert prov["adapter"] == "sentinel1-cog"
    assert "VV" in prov["polarisation"]
    assert "NO SAR BASELINE" in prov["baseline_status"]
    assert "weaker source" in (res.note or "")
    assert res.quality == "marginal"


def test_s1_analyse_near_noise_floor_is_unreliable_never_loss_signal(tmp_path, monkeypatch):
    adapter = S1.Sentinel1CogAdapter(cache_dir=tmp_path)
    item = _item()
    monkeypatch.setattr(adapter, "sas_token", lambda: "test-token")
    monkeypatch.setattr(
        adapter,
        "_fetch_xml",
        lambda item_id, key, href, tok: _xml(
            key.rsplit("-", 1)[-1], "calibration" if "calibration" in key else "noise"
        ),
    )

    def low(item_, pol, geometry, token):
        win = _window()[pol]
        row, col = int(win["row"]), int(win["col"])
        dn = np.full((5, 5), 30, dtype=np.uint16)  # low DN -> near/below noise floor
        rows = np.arange(row - 2, row + 3)[:, None] * np.ones((1, 5))
        cols = np.ones((5, 1)) * np.arange(col - 2, col + 3)[None, :]
        return {"dn": dn, "rows": rows, "cols": cols, "row": row - 2, "col": col - 2}

    monkeypatch.setattr(adapter, "_read_window", low)
    res = adapter._analyse(item, {"type": "Point", "coordinates": [74.50, 18.50]}, "test-token")
    assert res.provenance["sar_valid"] is False
    assert res.provenance["vv_valid"] is False
    assert res.provenance["vv_reliable"] is False
    assert res.provenance["vv_db"] < res.provenance["vv_reliability_threshold_db"]
    assert res.quality == "poor"
    assert "UNRELIABLE" in (res.note or "")
    assert "near or below the noise floor" in (res.note or "")
    assert "INVALID, never a loss signal" in (res.note or "")


def test_s1_lonlat_to_pixel_multi_point_roundtrip_from_recorded_gcps():
    """Solver self-consistency check (not absolute geolocation accuracy):
    4+ recorded GCP grid corners/interior round-trip, and the
    recorded 74.5/18.5 plot point matches the recorded DN window pixel."""
    gcps = _gcps()
    # 4 GCP grid points (corners + interior) must invert back to their row/col.
    for g in (gcps[0], gcps[10], gcps[100], gcps[-1]):
        row, col = S1.lonlat_to_pixel(gcps, g.x, g.y)
        assert row == pytest.approx(g.row, abs=1e-3)
        assert col == pytest.approx(g.col, abs=1e-3)
    # Recorded plot point: matches the 5x5 DN window centre (row 4021, col 12306).
    row, col = S1.lonlat_to_pixel(gcps, 74.5, 18.5)
    assert row == pytest.approx(4021, abs=0.5)
    assert col == pytest.approx(12306, abs=0.5)


# ---------------------------------------------------------------- scene pick
def test_s1_pick_scene_on_or_before_and_latest():
    item = _item()
    after = json.loads(json.dumps(item))
    after["id"] = "AFTER_CLAIM"
    after["properties"]["datetime"] = "2026-09-12T00:54:43Z"
    picked = S1.Sentinel1CogAdapter.pick_scene([item, after], end=date(2026, 9, 9))
    assert picked["id"] == item["id"]
    assert S1.Sentinel1CogAdapter.pick_scene([item, after], end=date(2026, 8, 31)) is None


# -------------------------------------------------------------------- token
def test_s1_sas_token_minted_once_and_reused_until_expiry(monkeypatch):
    import httpx

    S1.reset_sas_cache()
    calls = {"n": 0}
    body = json.dumps(
        {
            "token": "sig=abc",
            "msft:expiry": "2030-01-01T00:00:00Z",
        }
    ).encode()

    class FakeHttp:
        def _request(self, method, url, **kwargs):
            calls["n"] += 1
            return httpx.Response(200, content=body, request=httpx.Request(method, url))

    a = S1.Sentinel1CogAdapter(cache_dir=Path(__file__).parent / "_s1_tmp_a")
    b = S1.Sentinel1CogAdapter(cache_dir=Path(__file__).parent / "_s1_tmp_b")
    a.http = FakeHttp()
    b.http = FakeHttp()
    try:
        assert a.sas_token() == "sig=abc"
        assert b.sas_token() == "sig=abc"  # same process cache, different adapter
        assert calls["n"] == 1
        assert a.token_mints == 1 and b.token_mints == 0
        # Simulate expiry: a new token must be minted.
        S1._SAS_CACHE["expiry"] = time.time() - 10
        assert b.sas_token() == "sig=abc"
        assert calls["n"] == 2
    finally:
        S1.reset_sas_cache()
        for p in sorted(Path(__file__).parent.glob("_s1_tmp_*")):
            for f in sorted(p.rglob("*"), reverse=True):
                f.unlink() if f.is_file() else f.rmdir()
            p.rmdir()


# ----------------------------------------------------------------- fallbacks
def test_s1_failed_read_returns_labelled_stub_not_silent_zero(tmp_path, monkeypatch):
    adapter = S1.Sentinel1CogAdapter(cache_dir=tmp_path)
    monkeypatch.setattr(adapter, "search_items", lambda geometry, start, end: [])
    geom = {"type": "Point", "coordinates": [74.50, 18.50]}
    res = adapter.compute_statistic(geom, date(2026, 8, 28), date(2026, 9, 9))
    assert res.provenance["sample"] == "SYNTHETIC / OFFLINE SAMPLE"
    assert res.provenance["sar_valid"] is False
    assert "live_fallback_reason" in res.provenance
    assert "failed" in (res.note or "")
    assert res.quality == "poor"


def test_s1_outside_pilot_taluka_returns_stub_without_network(tmp_path, monkeypatch):
    adapter = S1.Sentinel1CogAdapter(cache_dir=tmp_path)

    def boom(*a, **k):
        raise AssertionError("network/search must not run outside the pilot talukas")

    monkeypatch.setattr(adapter, "search_items", boom)
    geom = {"type": "Point", "coordinates": [76.0, 20.0]}
    res = adapter.compute_statistic(geom, date(2026, 8, 28), date(2026, 9, 9))
    assert res.provenance["sample"] == "SYNTHETIC / OFFLINE SAMPLE"
    assert res.provenance["live_fallback_reason"] == "ValueError"
    assert res.provenance["sar_valid"] is False


def test_s1_result_cache_skips_network(tmp_path, monkeypatch):
    adapter = S1.Sentinel1CogAdapter(cache_dir=tmp_path)
    geom = {"type": "Point", "coordinates": [74.50, 18.50]}
    key = adapter._result_key(geom, date(2026, 8, 28), date(2026, 9, 9))
    adapter._cache_save(
        key,
        StatResult(
            value=-12.0,
            provenance={"adapter": "sentinel1-cog", "sar_valid": True},
            quality="marginal",
            note="cached",
        ),
    )

    def boom(*a, **k):
        raise AssertionError("network must not run on a cached result")

    monkeypatch.setattr(adapter, "search_items", boom)
    monkeypatch.setattr(adapter, "sas_token", boom)
    res = adapter.compute_statistic(geom, date(2026, 8, 28), date(2026, 9, 9))
    assert adapter.cache_hits == 1
    assert res.value == -12.0
    assert res.provenance["sar_valid"] is True
