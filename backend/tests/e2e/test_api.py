"""E2E tests on SYNTHETIC data. No test calls the network."""

import csv
import json
from datetime import date

import app.main as main_module
import pytest
from app.adapters import Sentinel1Adapter
from app.main import app
from fastapi.testclient import TestClient

client = TestClient(app)


def test_health():
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"


def test_score_claim_no_geometry_returned():
    claim = {
        "claim_id": "SYNTHETIC-CLAIM-0001",
        "plot_id": "SYNTHETIC-PLOT-001",
        "geometry": {"type": "Point", "coordinates": [74.5, 18.5]},
        "crop": "soybean",
        "season": "kharif",
        "claimed_loss_pct": 60.0,
        "taluka": "SOLAPUR",
        "village": "SYNTHETIC-VILLAGE",
        "district": "SOLAPUR",
        "claim_date": "2026-07-15",
    }
    r = client.post("/score", json=claim)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["claim_id"] == "SYNTHETIC-CLAIM-0001"
    assert "evidence_stress_index" in body
    assert 0 <= body["evidence_stress_index"] <= 100
    assert body["confidence"] in ("high", "medium", "low")
    assert body["review_priority"] in ("high", "medium", "low")
    assert 0 <= body["peer_percentile"] <= 100
    assert isinstance(body["reason_codes"], list)
    assert isinstance(body["indicators"], list)
    assert isinstance(body["flagged"], bool)
    # API never returns geometry (treated as identifying farm data)
    assert "geometry" not in body


def test_crop_calendar_endpoint():
    r = client.get("/crop-calendar")
    assert r.status_code == 200
    data = r.json()
    assert "soybean" in data
    assert "kharif" in data["soybean"]


def test_config_endpoint_marked_pilot():
    r = client.get("/config")
    assert r.status_code == 200
    data = r.json()
    assert "pilot-tuned" in data["note"]
    assert data["PEER_GROUP_MIN_SIZE"] == 10
    # The 3 dB noise-floor guard is a pilot default, not an ESA figure.
    assert data["S1_NOISE_FLOOR_MARGIN_DB"] == 3.0
    assert data["S1_NOISE_FLOOR_MARGIN_SOURCE"] == "pilot default (not an ESA figure)"
    # Stage 0: 30-day scene age cap and latest-clear picker are enabled.
    assert data["S2_CLAIM_LOOKBACK_DAYS"] == 30
    assert data["S2_SCENE_MAX_AGE_DAYS"] == 30
    assert data["S2_SCENE_PICKER"] == "latest_clear"
    assert data["S2_MAX_CANDIDATE_SCENES"] == 8


def test_synthetic_offline_label_propagates_to_output():
    claim = {
        "claim_id": "SYNTHETIC-CLAIM-0001",
        "plot_id": "SYNTHETIC-PLOT-0001",
        "geometry": {"type": "Point", "coordinates": [74.50, 18.50]},
        "crop": "soybean",
        "season": "kharif",
        "claimed_loss_pct": 60.0,
        "taluka": "SOLAPUR",
        "village": "SYNTHETIC-VILLAGE-01",
        "district": "SOLAPUR",
        "claim_date": "2026-07-15",
    }
    r = client.post("/score", json=claim)
    assert r.status_code == 200, r.text
    body = r.json()
    # every indicator carries the SYNTHETIC / OFFLINE SAMPLE provenance label
    assert len(body["indicators"]) == 5
    for ind in body["indicators"]:
        assert ind["provenance"].get("sample") == "SYNTHETIC / OFFLINE SAMPLE", ind["provenance"]
    # the output data_quality_note also carries the label
    assert "SYNTHETIC / OFFLINE SAMPLE" in (body["data_quality_note"] or "")


def test_pipeline_end_to_end_flag_fires_and_ndvi_primary():
    """End-to-end: NDVI primary contributes nonzero stress, peer percentile is real,
    and the flag can fire (claim 1: ESI 20 vs claimed 60 -> gap 40, low peer pct)."""
    rows = list(csv.DictReader(open("data/SYNTHETIC_claims.csv", encoding="utf-8")))
    assert len(rows) >= 1
    r = rows[0]
    claim = {
        "claim_id": r["claim_id"],
        "plot_id": r["plot_id"],
        "geometry": json.loads(r["geometry"]),
        "crop": r["crop"],
        "season": r["season"],
        "claimed_loss_pct": float(r["claimed_loss_pct"]),
        "taluka": r["taluka"],
        "village": r["village"],
        "district": r["district"],
        "claim_date": r["claim_date"],
    }
    body = client.post("/score", json=claim).json()
    # NDVI primary stress nonzero (not placeholder 0)
    ndvi = next(i for i in body["indicators"] if i["name"] == "ndvi_anomaly")
    assert ndvi["stress"] > 0.0, "NDVI primary should contribute stress"
    # SAR has no baseline: absolute sigma0 is context, stress is null
    sar = next(i for i in body["indicators"] if i["name"] == "sar_change")
    assert sar["stress"] is None
    assert sar["type"] == "context"
    # peer percentile is a real number in [0,100], not hardcoded 50 placeholder
    assert 0.0 <= body["peer_percentile"] <= 100.0
    # flag respects both tails: overstates case (claimed high vs ESI low) can be flagged
    # claim 1: ESI 20, claimed 60 -> overstated gap; peer low -> flagged
    assert body["flagged"] is True


# ---------------------------------------------------------------------------
# Error responses must not leak claim details (geometry, claim id, values)
# ---------------------------------------------------------------------------


def test_500_response_does_not_leak_claim_details(monkeypatch):
    secret_detail = "SECRET-CLAIM-0001 geometry [74.5, 18.5] internal failure"

    def boom(claim):
        raise RuntimeError(secret_detail)

    monkeypatch.setattr(main_module, "score_claim", boom)
    no_raise = TestClient(app, raise_server_exceptions=False)
    claim = {
        "claim_id": "SECRET-CLAIM-0001",
        "plot_id": "SECRET-PLOT-1",
        "geometry": {"type": "Point", "coordinates": [74.5, 18.5]},
        "crop": "soybean",
        "season": "kharif",
        "claimed_loss_pct": 60.0,
        "taluka": "SOLAPUR",
        "village": "SECRET-VILLAGE",
        "district": "SOLAPUR",
        "claim_date": "2026-07-15",
    }
    r = no_raise.post("/score", json=claim)
    assert r.status_code == 500
    assert r.json() == {"detail": "Internal server error"}
    assert "SECRET" not in r.text
    assert "74.5" not in r.text
    assert "RuntimeError" not in r.text


def test_422_response_does_not_echo_claim_values():
    claim = {
        "claim_id": "SECRET-CLAIM-0002",
        "plot_id": "SECRET-PLOT-2",
        "geometry": {"type": "Point", "coordinates": [74.55, 18.55]},
        "crop": "soybean",
        "season": "kharif",
        "claimed_loss_pct": 150.0,  # invalid: > 100
        "taluka": "SOLAPUR",
        "village": "SECRET-VILLAGE",
        "district": "SOLAPUR",
        "claim_date": "2026-07-15",
    }
    r = client.post("/score", json=claim)
    assert r.status_code == 422
    assert "SECRET" not in r.text
    assert "74.55" not in r.text
    assert "150" not in r.text
    detail = r.json()["detail"]
    assert any("claimed_loss_pct" in e["loc"] for e in detail)


def _claims_from_csv():
    rows = list(csv.DictReader(open("data/SYNTHETIC_claims.csv", encoding="utf-8")))
    out = []
    for r in rows:
        out.append(
            {
                "claim_id": r["claim_id"],
                "plot_id": r["plot_id"],
                "geometry": json.loads(r["geometry"]),
                "crop": r["crop"],
                "season": r["season"],
                "claimed_loss_pct": float(r["claimed_loss_pct"]),
                "taluka": r["taluka"],
                "village": r["village"],
                "district": r["district"],
                "claim_date": r["claim_date"],
            }
        )
    return out


def test_batch_score_endpoint_no_geometry():
    claims = _claims_from_csv()[:3]
    r = client.post("/score/batch", json={"claims": claims})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["count"] == 3
    assert len(body["results"]) == 3
    assert {x["claim_id"] for x in body["results"]} == {c["claim_id"] for c in claims}
    assert "geometry" not in r.text.lower()
    assert "SYNTHETIC / OFFLINE SAMPLE" in body["note"]
    for res in body["results"]:
        assert 0 <= res["evidence_stress_index"] <= 100
        assert isinstance(res["flagged"], bool)
        assert "approved" not in res and "rejected" not in res and "decision" not in res


def test_batch_empty_claims_rejected():
    r = client.post("/score/batch", json={"claims": []})
    assert r.status_code == 422


def test_validate_endpoint_known_answer():
    claims = _claims_from_csv()[:2]  # claim 1 flagged (ESI 20 vs 60), claim 2 unflagged (ESI 27 vs 20)
    body = {
        "claims": claims,
        "recheck": [
            # claim 1: flagged; field 10 vs claimed 60 -> gap 50 -> materially inaccurate -> confirmed
            {"claim_id": "SYNTHETIC-CLAIM-0001", "field_loss_pct": 10, "field_finding": "loss_not_confirmed"},
            # claim 2: unflagged; field 15 vs claimed 20 -> gap 5 -> accurate -> not missed
            {"claim_id": "SYNTHETIC-CLAIM-0002", "field_loss_pct": 15, "field_finding": "loss_not_confirmed"},
            # unknown claim id -> ignored
            {"claim_id": "NOT-IN-CLAIMS", "field_loss_pct": 90, "field_finding": "loss_confirmed"},
        ],
    }
    r = client.post("/validate", json=body)
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["total_rechecked"] == 2
    assert data["total_flags"] == 1
    assert data["confirmed_flags"] == 1
    assert data["unflagged_sampled"] == 1
    assert data["unflagged_with_loss"] == 0
    assert data["agreement_rate"] == 1.0
    assert data["precision"] == 1.0
    assert data["recall"] == 0.0
    assert data["pilot_target"] == 0.70
    assert data["meets_target"] is True
    # aggregate only: no claim ids or geometry in the response
    assert "SYNTHETIC-CLAIM" not in r.text
    assert "geometry" not in r.text.lower()


def test_export_helper_writes_csv_and_geojson(tmp_path):
    from app.export import run_export

    paths = run_export("data/SYNTHETIC_claims.csv", tmp_path)
    csv_text = paths["csv"].read_text(encoding="utf-8")
    assert "claim_id" in csv_text.splitlines()[0]
    assert "claimant_id" not in csv_text
    assert "geometry" not in csv_text.splitlines()[0]
    assert "SYNTHETIC / OFFLINE SAMPLE" in csv_text
    csv_rows = list(csv.DictReader(open(paths["csv"], encoding="utf-8")))
    assert len(csv_rows) == 8
    assert all(row["data_label"] == "SYNTHETIC / OFFLINE SAMPLE" for row in csv_rows)

    geo = json.loads(paths["geojson"].read_text(encoding="utf-8"))
    assert geo["type"] == "FeatureCollection"
    assert len(geo["features"]) == 8
    assert "SYNTHETIC / OFFLINE SAMPLE" in geo["description"]
    for feat in geo["features"]:
        assert feat["geometry"]["type"] in ("Point", "Polygon")
        assert "claimant_id" not in feat["properties"]
        assert "geometry_warning" in feat["properties"]
        assert feat["properties"]["data_label"] == "SYNTHETIC / OFFLINE SAMPLE"


def test_dashboard_served_with_local_assets_only():
    r = client.get("/dashboard/")
    assert r.status_code == 200
    html = r.text
    assert "leaflet/leaflet.js" in html
    assert "i18n.js" in html and "app.js" in html and "styles.css" in html
    assert "https://" not in html and "http://" not in html  # no CDN / external assets
    assert "SYNTHETIC / OFFLINE SAMPLE" in html
    assert "never approves or rejects" in html
    assert "claimant_id" not in html
    for asset in (
        "/dashboard/leaflet/leaflet.js",
        "/dashboard/leaflet/leaflet.css",
        "/dashboard/app.js",
        "/dashboard/i18n.js",
        "/dashboard/styles.css",
    ):
        assert client.get(asset).status_code == 200, asset
    app_js = client.get("/dashboard/app.js").text
    assert "/score/batch" in app_js
    assert "/local-data/SYNTHETIC_claims.geojson" in app_js
    assert "claimant_id" not in app_js
    i18n_js = client.get("/dashboard/i18n.js").text
    assert "CLAIM_OVERSTATES" in i18n_js and "मंजूर" in i18n_js  # EN + Marathi strings
    assert "Low vegetation: inspect" in i18n_js
    assert "Cloud or insufficient evidence" in i18n_js
    assert "कमी वनस्पती: तपासा" in i18n_js
    assert "मेघ किंवा अपुरे पुरावे" in i18n_js
    assert "col_subreason" in html
    # NO_EVIDENCE rows are sorted: low vegetation sub-reason first.
    assert "noEvidenceKind" in app_js and "state.queueTab === 'NO_EVIDENCE'" in app_js


def test_dashboard_local_claims_file_route():
    r = client.get("/local-data/SYNTHETIC_claims.geojson")
    assert r.status_code == 200
    geo = r.json()
    assert geo["type"] == "FeatureCollection"
    assert len(geo["features"]) >= 1
    assert all("claimant_id" not in f["properties"] for f in geo["features"])


def test_export_csv_formula_injection_guard(tmp_path):
    claims_csv = tmp_path / "claims.csv"
    claims_csv.write_text(
        "claim_id,plot_id,geometry,crop,season,claimed_loss_pct,taluka,village,district,claim_date\n"
        'SYNTHETIC-CLAIM-0001,SYNTHETIC-PLOT-0001,"{ ""type"": ""Point"", ""coordinates"": [74.5, 18.5] }",'
        'soybean,kharif,60,SOLAPUR,"=HYPERLINK(""http://x"")",SOLAPUR,2026-07-15\n',
        encoding="utf-8",
    )
    from app.export import run_export

    paths = run_export(claims_csv, tmp_path / "out")
    rows = list(csv.DictReader(open(paths["csv"], encoding="utf-8")))
    assert rows[0]["village"] == '\'=HYPERLINK("http://x")'
    assert rows[0]["claimed_loss_pct"] == "60.0"  # numeric columns unchanged


def test_local_data_allowlist_blocks_traversal():
    assert client.get("/local-data/SYNTHETIC_claims.geojson").status_code == 200
    assert client.get("/local-data/SYNTHETIC_claims.csv").status_code == 200
    # Only the two allowlisted files are served; nothing else (no traversal, no samples, no .env)
    for path in [
        "/local-data/..%2f..%2fbackend%2f.env",
        "/local-data/..%2f.env.example",
        "/local-data/%2e%2e%2f.env",
        "/local-data/%2e%2e/%2e%2e/backend/.env.example",
        "/local-data/generate_sample_rasters.py",
        "/local-data/samples/SYNTHETIC_sentinel2_sample.npy",
        "/local-data/SYNTHETIC_recheck.csv",
        "/local-data/",
    ]:
        r = client.get(path)
        assert r.status_code == 404, (path, r.status_code)
        assert "SECRET" not in r.text and "content" not in r.text.lower() or r.status_code == 404


def test_cors_not_enabled():
    from starlette.middleware.cors import CORSMiddleware

    assert not any(getattr(m, "cls", None) is CORSMiddleware for m in app.user_middleware)
    r = client.get("/health", headers={"Origin": "http://evil.example"})
    headers = {k.lower() for k in r.headers}
    assert "access-control-allow-origin" not in headers
    assert "access-control-allow-credentials" not in headers
    pre = client.options(
        "/health",
        headers={"Origin": "http://evil.example", "Access-Control-Request-Method": "GET"},
    )
    pre_headers = {k.lower() for k in pre.headers}
    assert "access-control-allow-origin" not in pre_headers


def test_peer_percentile_uses_claim_ndvi_stress_and_ignores_absolute_sar(monkeypatch):
    """Peer percentile input = NDVI outcome stress only. High cloud does not
    switch to absolute SAR (no SAR baseline), so stress stays 0.35 not 1.0."""
    import app.main as main_module
    from app.adapters.base import StatResult
    from app.schema import ClaimInput

    class FakeS2:
        def compute_statistic(self, geometry, start, end):
            return StatResult(
                value=0.35,  # NDVI anomaly -0.20 -> NDVI stress 0.35
                provenance={"source": "Sentinel-2 L2A", "sample": "SYNTHETIC / OFFLINE SAMPLE", "clear_fraction": 0.60},
                quality="poor",
                note="cloud_fraction=0.600",  # above CLOUD_THRESHOLD; NDVI still valid
            )

        def compute_baseline_ndvi(self):
            return 0.55

    class FakeS1:
        live = True

        def compute_statistic(self, geometry, start, end):
            return StatResult(
                value=-11.98,  # absolute sigma0 dB, not a change; never scored
                provenance={
                    "source": "Sentinel-1 GRD",
                    "adapter": "sentinel1-cog",
                    "item_id": "S1_TEST",
                    "acquisition_date": "2026-07-14",
                    "vv_db": -11.98,
                    "vh_db": -19.87,
                    "sar_valid": True,
                },
                quality="marginal",
                note="",
            )

    real_get_adapter = main_module.get_adapter

    def fake_get_adapter(name):
        if name == "sentinel2":
            return FakeS2()
        if name == "sentinel1":
            return FakeS1()
        return real_get_adapter(name)

    captured = {}
    real_peer = main_module.compute_peer_percentile

    def spy(claim, peers, claim_stress):
        captured["claim_stress"] = claim_stress
        return real_peer(claim, peers, claim_stress)

    monkeypatch.setattr(main_module, "get_adapter", fake_get_adapter)
    monkeypatch.setattr(main_module, "compute_peer_percentile", spy)

    claim = ClaimInput(
        claim_id="SYNTHETIC-CLAIM-0001",
        plot_id="SYNTHETIC-PLOT-0001",
        geometry={"type": "Point", "coordinates": [74.5, 18.5]},
        crop="soybean",
        season="kharif",
        claimed_loss_pct=60.0,
        taluka="SOLAPUR",
        village="SYNTHETIC-VILLAGE-01",
        district="SOLAPUR",
        claim_date="2026-07-15",
    )
    result = main_module.score_claim(claim)
    assert result.evidence_stress_index == 35  # 100 * NDVI stress 0.35
    assert captured["claim_stress"] == pytest.approx(0.35)  # ranks NDVI stress
    sar = next(i for i in result.indicators if i.name == "sar_change")
    assert sar.stress is None and sar.anomaly is None and sar.type == "context"


def test_peer_group_excludes_peers_without_outcome_stress(monkeypatch):
    """SAR-only peers (stress_outcome None) are excluded from the peer pool."""
    import app.main as main_module

    template = main_module._load_claims_store()[0]
    claim = {**template, "claim_id": "C1", "village": "V1", "taluka": "T1"}
    store = [
        claim,
        {**template, "claim_id": "C2", "village": "V1", "taluka": "T1"},
        {**template, "claim_id": "C3", "village": "V1", "taluka": "T1"},
    ]
    monkeypatch.setattr(
        main_module,
        "_peer_stress",
        lambda p: None if p["claim_id"] == "C2" else 0.2,
    )
    peers = main_module._build_peer_group(claim, store)
    ids = {p["claim_id"] for p in peers}
    assert ids == {"C3"}  # C2 has no score (SAR-only) -> excluded


def test_peer_group_excludes_the_claim_itself():
    import app.main as main_module

    # Full rows (geometry, claim_date, ...) so the peer stress can be recomputed.
    template = main_module._load_claims_store()[0]
    claim = {**template, "claim_id": "C1", "village": "V1", "taluka": "T1"}
    store = [
        claim,
        {**template, "claim_id": "C2", "village": "V1", "taluka": "T1"},
        {**template, "claim_id": "C3", "village": "V2", "taluka": "T1"},
        {**template, "claim_id": "C4", "crop": "cotton", "village": "V1", "taluka": "T1"},
    ]
    peers = main_module._build_peer_group(claim, store)
    ids = {p["claim_id"] for p in peers}
    assert "C1" not in ids  # self excluded
    assert "C4" not in ids  # other crop excluded
    assert "C2" in ids and "C3" in ids  # widened to taluka (village has 1 peer < min size)


def test_live_chirps_mode_returns_real_provenance_not_synthetic(tmp_path, monkeypatch):
    """ADAPTER_MODE=live with local CHIRPS COGs (no network): rainfall indicator carries
    real CHIRPS v3 source and dates; live S2 without creds falls back (labelled)
    without any network call."""
    from datetime import date

    import numpy as np
    import rasterio
    from app.adapters.chirps_live import plan_components
    from app.deps import settings
    from rasterio.shutil import copy as rio_copy
    from rasterio.transform import from_origin

    base = tmp_path / "chirps"

    def write_window(year):
        # Season-to-date window 2026-06-15..2026-07-15 (31 days): 6 pentads + 1 edge day
        for comp in plan_components(date(year, 6, 15), date(year, 7, 15)):
            if comp.kind == "pentad":
                path = base / "pentads" / "global" / "cogs" / f"chirps-v3.0.{comp.code}.cog"
            else:
                d = comp.start
                path = (
                    base
                    / "daily"
                    / "final"
                    / "rnl"
                    / "cogs"
                    / str(year)
                    / f"chirps-v3.0.rnl.{d.year}.{d.month:02d}.{d.day:02d}.cog"
                )
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp.tif")
            with rasterio.open(
                tmp,
                "w",
                driver="GTiff",
                width=20,
                height=20,
                count=1,
                dtype="float32",
                crs="EPSG:4326",
                transform=from_origin(74.0, 19.0, 0.05, 0.05),
            ) as dst:
                dst.write(np.full((20, 20), 10.0, dtype=np.float32), 1)
            rio_copy(tmp, path, driver="COG")
            tmp.unlink()

    for year in [*range(1991, 2021), 2026]:  # CHIRPS 1991-2020 normal + 2026 observation
        write_window(year)

    monkeypatch.setattr(settings, "CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(settings, "ADAPTER_MODE", "live")
    monkeypatch.setattr(settings, "CHIRPS_BASE_URL", str(base))
    monkeypatch.setattr(settings, "CDSE_USERNAME", "")
    monkeypatch.setattr(settings, "CDSE_PASSWORD", "")
    monkeypatch.setattr(settings, "S2_LIVE_ROUTE", "odata")
    # No network for Sentinel-1 in tests: use the labelled offline stub.
    from app.adapters import Sentinel1Adapter

    real_get_adapter = main_module.get_adapter
    monkeypatch.setattr(
        main_module,
        "get_adapter",
        lambda name: Sentinel1Adapter() if name == "sentinel1" else real_get_adapter(name),
    )

    claim = {
        "claim_id": "SYNTHETIC-CLAIM-0001",
        "plot_id": "SYNTHETIC-PLOT-0001",
        "geometry": {"type": "Point", "coordinates": [74.5, 18.5]},
        "crop": "soybean",
        "season": "kharif",
        "claimed_loss_pct": 60.0,
        "taluka": "SOLAPUR",
        "village": "SYNTHETIC-VILLAGE-01",
        "district": "SOLAPUR",
        "claim_date": "2026-07-15",
    }
    r = client.post("/score", json=claim)
    assert r.status_code == 200, r.text
    body = r.json()
    rain = [i for i in body["indicators"] if i["provenance"].get("adapter") == "chirps-live"]
    assert len(rain) == 1
    rain = rain[0]
    prov = rain["provenance"]
    assert prov["source"] == "CHIRPS v3"
    # season-to-date window for soybean kharif, claim 2026-07-15: 06-15..07-15 (31 days)
    assert prov["acquisition_window"] == "2026-06-15 to 2026-07-15"
    assert prov["days"] == 31
    assert prov["window_days"] == 31
    assert prov["window_start"] == "2026-06-15"
    assert prov["window_end"] == "2026-07-15"
    assert prov["rainfall_min_window_days"] == 30
    assert prov["data_status"] == "final"
    assert len(prov["components"]) == 7  # 1 edge day + 6 pentads
    assert prov["components"][0]["product"] == "daily rnl final"
    assert [c["product"] for c in prov["components"][1:]] == ["pentad final"] * 6
    assert "sample" not in prov
    assert "SYNTHETIC" not in json.dumps(prov)
    # real observation (7 components x 10 mm = 70 mm) vs same-window 30-year normal (70 mm)
    assert rain["value"] == 70.0
    assert rain["baseline"] == 70.0
    assert rain["anomaly"] == 0.0
    assert rain["stress"] == 0.0
    assert prov["normal_source"] == "CHIRPS v3 climatology"
    assert prov["normal_period"] == "1991-2020"
    assert prov["normal_years_count"] == 30
    assert prov["normal_missing_years"] == []
    assert prov["anomaly_unit"] == "fraction of normal"
    # pipeline-level synthetic dependencies are disclosed, not hidden
    note = body["data_quality_note"] or ""
    assert "peer group: SYNTHETIC / OFFLINE SAMPLE claims store" in note
    # S2 live fell back (no creds) and is labelled SYNTHETIC / OFFLINE SAMPLE
    ndvi = [i for i in body["indicators"] if i["provenance"].get("source") == "Sentinel-2 L2A"][0]
    assert ndvi["provenance"].get("sample") == "SYNTHETIC / OFFLINE SAMPLE"
    assert ndvi["provenance"].get("live_fallback_reason") == "RuntimeError"
    assert "SYNTHETIC / OFFLINE SAMPLE" in note
    # every NDVI anomaly in live mode carries the baseline warning
    assert ndvi["provenance"]["baseline_status"] == "BASELINE SYNTHETIC - NOT FOR INTERPRETATION"
    assert "BASELINE SYNTHETIC - NOT FOR INTERPRETATION" in (ndvi["note"] or "")


def test_live_chirps_without_climatology_does_not_use_synthetic_normal(tmp_path, monkeypatch):
    """Live CHIRPS observation with no 1991-2020 normal files: the anomaly is not
    computed (never a synthetic normal mixed with real CHIRPS mm)."""
    from datetime import date

    import numpy as np
    import rasterio
    from app.adapters.chirps_live import plan_components
    from app.deps import settings
    from rasterio.shutil import copy as rio_copy
    from rasterio.transform import from_origin

    base = tmp_path / "chirps"
    for comp in plan_components(date(2026, 6, 15), date(2026, 7, 15)):
        if comp.kind == "pentad":
            path = base / "pentads" / "global" / "cogs" / f"chirps-v3.0.{comp.code}.cog"
        else:
            d = comp.start
            path = (
                base
                / "daily"
                / "final"
                / "rnl"
                / "cogs"
                / "2026"
                / f"chirps-v3.0.rnl.{d.year}.{d.month:02d}.{d.day:02d}.cog"
            )
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp.tif")
        with rasterio.open(
            tmp,
            "w",
            driver="GTiff",
            width=20,
            height=20,
            count=1,
            dtype="float32",
            crs="EPSG:4326",
            transform=from_origin(74.0, 19.0, 0.05, 0.05),
        ) as dst:
            dst.write(np.full((20, 20), 10.0, dtype=np.float32), 1)
        rio_copy(tmp, path, driver="COG")
        tmp.unlink()

    monkeypatch.setattr(settings, "CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(settings, "ADAPTER_MODE", "live")
    monkeypatch.setattr(settings, "CHIRPS_BASE_URL", str(base))
    monkeypatch.setattr(settings, "CDSE_USERNAME", "")
    monkeypatch.setattr(settings, "CDSE_PASSWORD", "")
    from app.adapters import Sentinel1Adapter

    real_get_adapter = main_module.get_adapter
    monkeypatch.setattr(
        main_module,
        "get_adapter",
        lambda name: Sentinel1Adapter() if name == "sentinel1" else real_get_adapter(name),
    )
    claim = {
        "claim_id": "SYNTHETIC-CLAIM-0001",
        "plot_id": "SYNTHETIC-PLOT-0001",
        "geometry": {"type": "Point", "coordinates": [74.5, 18.5]},
        "crop": "soybean",
        "season": "kharif",
        "claimed_loss_pct": 60.0,
        "taluka": "SOLAPUR",
        "village": "SYNTHETIC-VILLAGE-01",
        "district": "SOLAPUR",
        "claim_date": "2026-07-15",
    }
    r = client.post("/score", json=claim)
    assert r.status_code == 200, r.text
    body = r.json()
    rain = [i for i in body["indicators"] if i["provenance"].get("adapter") == "chirps-live"][0]
    assert rain["value"] == 70.0
    assert rain["baseline"] is None
    assert rain["anomaly"] is None
    assert rain["stress"] == 0.0
    assert rain["quality"] == "poor"
    assert "SYNTHETIC" not in json.dumps(rain["provenance"])
    assert "rainfall anomaly: CHIRPS climatology normal unavailable — not computed" in (body["data_quality_note"] or "")


def test_live_sentinel2_with_synthetic_baseline_is_disclosed(tmp_path, monkeypatch):
    """A real Sentinel-2 observation keeps its real source/date; the still-synthetic
    NDVI baseline is disclosed in the indicator provenance and data_quality_note."""
    from datetime import date

    from app.adapters.base import StatResult
    from app.schema import ClaimInput

    class FakeLiveS2:
        live = True

        def compute_statistic(self, geometry, start, end):
            return StatResult(
                value=0.52,
                provenance={
                    "source": "Sentinel-2 L2A",
                    "version": "processing baseline 05.12",
                    "acquisition_window": "2026-07-14T05:32:41Z",
                    "adapter": "sentinel2-live",
                    "acquisition_date": "2026-07-14",
                    "item_id": "S2A_TEST",
                },
                quality="good",
                note="cloud_fraction=0.050; item=S2A_TEST; valid_pixels=100",
            )

        def compute_baseline_ndvi(self):
            return 0.55

    from app.deps import settings

    monkeypatch.setattr(settings, "ADAPTER_MODE", "live")
    # Keep CHIRPS offline-local (no network): missing local files -> labelled fallback.
    monkeypatch.setattr(settings, "CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(settings, "CHIRPS_BASE_URL", str(tmp_path / "no-chirps"))
    real_get_adapter = main_module.get_adapter
    monkeypatch.setattr(
        main_module,
        "get_adapter",
        lambda name: FakeLiveS2()
        if name == "sentinel2"
        else (Sentinel1Adapter() if name == "sentinel1" else real_get_adapter(name)),
    )
    claim = ClaimInput(
        claim_id="SYNTHETIC-CLAIM-0001",
        plot_id="SYNTHETIC-PLOT-0001",
        geometry={"type": "Point", "coordinates": [74.5, 18.5]},
        crop="soybean",
        season="kharif",
        claimed_loss_pct=60.0,
        taluka="SOLAPUR",
        village="SYNTHETIC-VILLAGE-01",
        district="SOLAPUR",
        claim_date=date(2026, 7, 15),
    )
    result = main_module.score_claim(claim)
    ndvi = [i for i in result.indicators if i.provenance.get("source") == "Sentinel-2 L2A"][0]
    assert ndvi.provenance["adapter"] == "sentinel2-live"
    assert ndvi.provenance["acquisition_date"] == "2026-07-14"
    assert "sample" not in ndvi.provenance
    assert "SYNTHETIC / OFFLINE SAMPLE" in ndvi.provenance["baseline_source"]
    marker = "BASELINE SYNTHETIC - NOT FOR INTERPRETATION"
    assert ndvi.provenance["baseline_status"] == marker
    assert ndvi.note.startswith(marker)
    assert f"NDVI anomaly: {marker}" in (result.data_quality_note or "")


def test_live_sentinel2_inside_pilot_taluka_uses_real_baseline_label(tmp_path, monkeypatch):
    """A claim inside a pilot taluka gets the real (limited) baseline and label;
    the SYNTHETIC marker is not shown there."""
    from datetime import date

    from app.adapters.base import StatResult
    from app.deps import settings
    from app.schema import ClaimInput

    class FakeLiveS2:
        live = True

        def compute_statistic(self, geometry, start, end):
            return StatResult(
                value=0.52,
                provenance={
                    "source": "Sentinel-2 L2A",
                    "version": "processing baseline 05.12",
                    "acquisition_window": "2026-07-14T05:32:41Z",
                    "adapter": "sentinel2-cog",
                    "acquisition_date": "2026-07-14",
                    "item_id": "S2A_TEST",
                },
                quality="good",
                note="cloud_fraction=0.050; item=S2A_TEST; valid_pixels=100",
            )

        def baseline_for(self, geometry, reference_date=None, reference_basis=None):
            # Claim date is 2026-07-15; the NDVI scene acquisition date is 2026-07-14.
            assert reference_date == date(2026, 7, 14)
            assert reference_basis == "ndvi_scene_acquisition_date"
            return 0.42, {
                "baseline_label": "BASELINE REAL (5 years, c1, limited, cropland-only, not crop-specific)",
                "baseline_spread": 0.175,
                "baseline_level": "taluka",
                "baseline_taluka": "taluka_A_43QDA",
                "baseline_n_years": 5,
                "baseline_years": [2018, 2019, 2020, 2023, 2025],
                "baseline_collection": "sentinel-2-c1-l2a",
                "baseline_source": "Sentinel-2 c1 COG cloud-masked median NDVI, taluka-level normal",
                "baseline_limitations": "taluka-level normal (not per-plot)",
                "baseline_reference_date": "2026-07-14",
                "baseline_reference_basis": "ndvi_scene_acquisition_date",
                "baseline_reference_doy": 195,
                "baseline_window": "scene DOY 195 +/- 15 days",
            }

        def compute_baseline_ndvi(self):
            return 0.55

    monkeypatch.setattr(settings, "ADAPTER_MODE", "live")
    # Keep CHIRPS offline-local (no network): missing local files -> labelled fallback.
    monkeypatch.setattr(settings, "CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(settings, "CHIRPS_BASE_URL", str(tmp_path / "no-chirps"))
    real_get_adapter = main_module.get_adapter
    monkeypatch.setattr(
        main_module,
        "get_adapter",
        lambda name: FakeLiveS2()
        if name == "sentinel2"
        else (Sentinel1Adapter() if name == "sentinel1" else real_get_adapter(name)),
    )
    claim = ClaimInput(
        claim_id="SYNTHETIC-CLAIM-0001",
        plot_id="SYNTHETIC-PLOT-0001",
        geometry={"type": "Point", "coordinates": [74.6, 18.55]},
        crop="soybean",
        season="kharif",
        claimed_loss_pct=60.0,
        taluka="SOLAPUR",
        village="SYNTHETIC-VILLAGE-01",
        district="SOLAPUR",
        claim_date=date(2026, 7, 15),
    )
    result = main_module.score_claim(claim)
    ndvi = [i for i in result.indicators if i.provenance.get("source") == "Sentinel-2 L2A"][0]
    marker = "BASELINE REAL (5 years, c1, limited, cropland-only, not crop-specific)"
    assert ndvi.provenance["baseline_status"] == marker
    assert ndvi.provenance["baseline_spread"] == 0.175
    assert ndvi.provenance["baseline_level"] == "taluka"
    assert ndvi.provenance["baseline_n_years"] == 5
    assert ndvi.provenance["baseline_taluka"] == "taluka_A_43QDA"
    assert ndvi.provenance["baseline_reference_date"] == "2026-07-14"
    assert ndvi.provenance["baseline_reference_basis"] == "ndvi_scene_acquisition_date"
    assert ndvi.provenance["baseline_reference_doy"] == 195
    assert ndvi.provenance["baseline_window"] == "scene DOY 195 +/- 15 days"
    assert ndvi.note.startswith(marker)
    assert "BASELINE SYNTHETIC" not in ndvi.note
    # baseline value 0.42 was used for the anomaly
    assert ndvi.baseline == 0.42
    note = result.data_quality_note or ""
    assert f"NDVI baseline: {marker}" in note
    assert "BASELINE SYNTHETIC" not in note


def test_live_sentinel2_baseline_uses_claim_date_only_when_no_scene_date(tmp_path, monkeypatch):
    """Fallback: a synthetic/offline NDVI result has no real scene date, so the
    baseline reference is the claim date and the provenance says so."""
    from datetime import date

    from app.adapters.base import StatResult
    from app.deps import settings
    from app.schema import ClaimInput

    class FakeLiveS2:
        live = True

        def compute_statistic(self, geometry, start, end):
            return StatResult(
                value=0.52,
                provenance={
                    "source": "Sentinel-2 L2A",
                    "version": "processing baseline 05.12",
                    "acquisition_window": "2026-07-14T05:32:41Z",
                    "adapter": "sentinel2-live",
                    "acquisition_date": "2026-07-14",
                    "item_id": "S2A_TEST",
                    "sample": "SYNTHETIC / OFFLINE SAMPLE",
                },
                quality="poor",
                note="cloud_fraction=0.050; item=S2A_TEST; valid_pixels=100",
            )

        def baseline_for(self, geometry, reference_date=None, reference_basis=None):
            # NDVI provenance has a sample label, so no real scene date exists.
            assert reference_date == date(2026, 7, 15)
            assert reference_basis == "claim_date_fallback"
            return 0.42, {
                "baseline_label": "BASELINE REAL (5 years, c1, limited, cropland-only, not crop-specific)",
                "baseline_spread": 0.175,
                "baseline_level": "taluka",
                "baseline_taluka": "taluka_A_43QDA",
                "baseline_n_years": 5,
                "baseline_years": [2018, 2019, 2020, 2023, 2025],
                "baseline_collection": "sentinel-2-c1-l2a",
                "baseline_source": "Sentinel-2 c1 COG cloud-masked median NDVI, taluka-level normal",
                "baseline_limitations": "taluka-level normal (not per-plot)",
                "baseline_reference_date": "2026-07-15",
                "baseline_reference_basis": "claim_date_fallback",
                "baseline_reference_doy": 196,
                "baseline_window": "claim DOY 196 +/- 15 days",
            }

        def compute_baseline_ndvi(self):
            return 0.55

    monkeypatch.setattr(settings, "ADAPTER_MODE", "live")
    monkeypatch.setattr(settings, "CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(settings, "CHIRPS_BASE_URL", str(tmp_path / "no-chirps"))
    real_get_adapter = main_module.get_adapter
    monkeypatch.setattr(
        main_module,
        "get_adapter",
        lambda name: FakeLiveS2()
        if name == "sentinel2"
        else (Sentinel1Adapter() if name == "sentinel1" else real_get_adapter(name)),
    )
    claim = ClaimInput(
        claim_id="SYNTHETIC-CLAIM-0001",
        plot_id="SYNTHETIC-PLOT-0001",
        geometry={"type": "Point", "coordinates": [74.6, 18.55]},
        crop="soybean",
        season="kharif",
        claimed_loss_pct=60.0,
        taluka="SOLAPUR",
        village="SYNTHETIC-VILLAGE-01",
        district="SOLAPUR",
        claim_date=date(2026, 7, 15),
    )
    result = main_module.score_claim(claim)
    ndvi = [i for i in result.indicators if i.provenance.get("source") == "Sentinel-2 L2A"][0]
    assert ndvi.provenance["baseline_reference_date"] == "2026-07-15"
    assert ndvi.provenance["baseline_reference_basis"] == "claim_date_fallback"
    assert ndvi.provenance["baseline_window"] == "claim DOY 196 +/- 15 days"


def test_cloud_invalid_ndvi_has_no_anomaly_no_crop_code_and_sar_is_context(monkeypatch):
    """Cloud=1.0 plot: NDVI invalid (no anomaly, no CROP_NOT_DETECTED); real SAR is
    context only (absolute sigma0 not scored), so evidence is insufficient."""
    from app.adapters.base import StatResult
    from app.schema import ClaimInput

    class FakeS2:
        def compute_statistic(self, geometry, start, end):
            return StatResult(
                value=0.05,  # would give a large negative anomaly if used
                provenance={"source": "Sentinel-2 L2A", "clear_fraction": 0.0, "sample": "SYNTHETIC / OFFLINE SAMPLE"},
                quality="poor",
                note="cloud_fraction=1.000; no cloud-free pixels",
            )

        def compute_baseline_ndvi(self):
            return 0.55

    class FakeS1:
        live = True

        def compute_statistic(self, geometry, start, end):
            return StatResult(
                value=-11.98,
                provenance={
                    "source": "Sentinel-1 GRD",
                    "adapter": "sentinel1-cog",
                    "item_id": "S1_TEST",
                    "acquisition_date": "2026-07-14",
                    "vv_db": -11.98,
                    "vh_db": -19.87,
                    "sar_valid": True,
                },
                quality="marginal",
                note="",
            )

    real_get_adapter = main_module.get_adapter
    monkeypatch.setattr(
        main_module,
        "get_adapter",
        lambda name: FakeS2() if name == "sentinel2" else (FakeS1() if name == "sentinel1" else real_get_adapter(name)),
    )
    claim = ClaimInput(
        claim_id="SYNTHETIC-CLAIM-0001",
        plot_id="SYNTHETIC-PLOT-0001",
        geometry={"type": "Point", "coordinates": [74.5, 18.5]},
        crop="soybean",
        season="kharif",
        claimed_loss_pct=60.0,
        taluka="SOLAPUR",
        village="SYNTHETIC-VILLAGE-01",
        district="SOLAPUR",
        claim_date="2026-07-15",
    )
    result = main_module.score_claim(claim)
    ndvi = next(i for i in result.indicators if i.name == "ndvi_anomaly")
    assert ndvi.value is None
    assert ndvi.anomaly is None
    assert ndvi.stress == 0.0
    assert ndvi.provenance["ndvi_valid"] is False
    assert ndvi.provenance["clear_fraction"] == 0.0
    assert ndvi.quality == "poor"
    cp = next(i for i in result.indicators if i.name == "crop_presence")
    assert cp.provenance["crop_checked"] is False
    codes = {c.code for c in result.reason_codes}
    assert "CROP_NOT_DETECTED" not in codes
    assert "INSUFFICIENT_EVIDENCE" in codes
    assert "NDVI_SAR_CONFLICT" not in codes
    # No baseline-backed outcome evidence: ESI null, never SAR absolute sigma0.
    assert result.evidence_stress_index is None
    assert result.flagged is False
    sar = next(i for i in result.indicators if i.name == "sar_change")
    assert sar.stress is None and sar.anomaly is None
    assert sar.type == "context" and sar.value == -11.98
    note = sar.note or ""
    assert "VV=-11.98 dB" in note and "VH=-19.87 dB" in note
    assert "S1_TEST" in note and "2026-07-14" in note


def test_invalid_ndvi_with_stub_sar_and_sm_is_insufficient_evidence(monkeypatch):
    """Cloud=1.0 NDVI + synthetic SAR/SM stubs -> INSUFFICIENT EVIDENCE: NEEDS
    HUMAN REVIEW; ESI null (never stress 0), not flagged, not cleared."""
    import app.main as main_module
    from app.adapters.base import StatResult
    from app.schema import ClaimInput

    class FakeS2:
        def compute_statistic(self, geometry, start, end):
            return StatResult(
                value=0.05,  # would give a large negative anomaly if used
                provenance={"source": "Sentinel-2 L2A", "clear_fraction": 0.0, "sample": "SYNTHETIC / OFFLINE SAMPLE"},
                quality="poor",
                note="cloud_fraction=1.000; no cloud-free pixels",
            )

        def compute_baseline_ndvi(self):
            return 0.55

    class FakeS1Stub:
        live = False

        def compute_statistic(self, geometry, start, end):
            return StatResult(
                value=-0.5,  # stub would give SAR stress 1.0 if used
                provenance={"source": "Sentinel-1 GRD", "sample": "SYNTHETIC / OFFLINE SAMPLE"},
                quality="marginal",
                note="",
            )

    real_get_adapter = main_module.get_adapter
    monkeypatch.setattr(
        main_module,
        "get_adapter",
        lambda name: FakeS2()
        if name == "sentinel2"
        else (FakeS1Stub() if name == "sentinel1" else real_get_adapter(name)),
    )
    claim = ClaimInput(
        claim_id="SYNTHETIC-CLAIM-0001",
        plot_id="SYNTHETIC-PLOT-0001",
        geometry={"type": "Point", "coordinates": [74.5, 18.5]},
        crop="soybean",
        season="kharif",
        claimed_loss_pct=60.0,
        taluka="SOLAPUR",
        village="SYNTHETIC-VILLAGE-01",
        district="SOLAPUR",
        claim_date="2026-07-15",
    )
    result = main_module.score_claim(claim)
    assert result.evidence_stress_index is None
    assert result.evidence_status == "INSUFFICIENT EVIDENCE: NEEDS HUMAN REVIEW"
    assert result.flagged is False
    assert result.confidence == "low"
    assert result.review_priority == "high"
    assert result.peer_percentile is None
    assert result.queue == "NO_EVIDENCE"
    assert result.no_evidence_reason == "CLOUD_OR_INSUFFICIENT_EVIDENCE"
    codes = {c.code for c in result.reason_codes}
    assert "INSUFFICIENT_EVIDENCE" in codes
    # No claim-direction code without real evidence; context codes may remain.
    assert codes <= {"INSUFFICIENT_EVIDENCE", "RAINFALL_DEFICIT"}
    assert "CLAIM_OVERSTATES" not in codes
    assert "CLAIM_UNDERSTATES" not in codes
    assert "SUPPORTS_CLAIM" not in codes
    assert "CROP_NOT_DETECTED" not in codes
    assert "INSUFFICIENT EVIDENCE: NEEDS HUMAN REVIEW" in (result.data_quality_note or "")


def test_invalid_ndvi_with_real_sar_is_insufficient_with_sar_context(monkeypatch):
    """Real SAR (reliable VV/VH) with invalid NDVI: no SAR baseline means
    insufficient evidence for scoring; SAR is context (VV/VH, scene, date),
    ESI null, never flagged or cleared."""
    import app.main as main_module
    from app.adapters.base import StatResult
    from app.schema import ClaimInput

    class FakeS2:
        def compute_statistic(self, geometry, start, end):
            return StatResult(
                value=0.05,
                provenance={"source": "Sentinel-2 L2A", "clear_fraction": 0.0},
                quality="poor",
                note="cloud_fraction=1.000; no cloud-free pixels",
            )

        def compute_baseline_ndvi(self):
            return 0.55

    class FakeRealS1:
        live = True

        def compute_statistic(self, geometry, start, end):
            # Lookback window ends on the claim date (no scene after it).
            assert end == date(2026, 7, 15)
            assert start == date(2026, 7, 3)
            return StatResult(
                value=-11.98,
                provenance={
                    "source": "Sentinel-1 GRD",
                    "adapter": "sentinel1-cog",
                    "item_id": "S1D_IW_GRDH_1SDV_20260901T005430_004377_008165",
                    "acquisition_date": "2026-07-10",
                    "orbit_state": "descending",
                    "vv_db": -11.98,
                    "vh_db": -19.87,
                    "vv_valid": True,
                    "vh_valid": True,
                    "sar_valid": True,
                    "calibration_applied": True,
                    "weaker_source": True,
                    "vv_noise_floor_db": -22.0,
                    "vv_reliability_threshold_db": -19.0,
                },
                quality="marginal",
                note="sigma0 VV=-11.98 dB, VH=-19.87 dB; reliable above noise-floor threshold",
            )

    real_get_adapter = main_module.get_adapter
    monkeypatch.setattr(
        main_module,
        "get_adapter",
        lambda name: FakeS2()
        if name == "sentinel2"
        else (FakeRealS1() if name == "sentinel1" else real_get_adapter(name)),
    )
    claim = ClaimInput(
        claim_id="SYNTHETIC-CLAIM-0001",
        plot_id="SYNTHETIC-PLOT-0001",
        geometry={"type": "Point", "coordinates": [74.5, 18.5]},
        crop="soybean",
        season="kharif",
        claimed_loss_pct=60.0,
        taluka="SOLAPUR",
        village="SYNTHETIC-VILLAGE-01",
        district="SOLAPUR",
        claim_date="2026-07-15",
    )
    result = main_module.score_claim(claim)
    assert result.evidence_stress_index is None
    assert result.evidence_status == "INSUFFICIENT EVIDENCE: NEEDS HUMAN REVIEW"
    assert result.flagged is False
    assert result.confidence == "low"
    assert result.review_priority == "high"
    assert result.peer_percentile is None
    assert result.queue == "NO_EVIDENCE"
    assert result.no_evidence_reason == "CLOUD_OR_INSUFFICIENT_EVIDENCE"
    codes = {c.code for c in result.reason_codes}
    assert "INSUFFICIENT_EVIDENCE" in codes
    assert codes <= {"INSUFFICIENT_EVIDENCE", "RAINFALL_DEFICIT"}
    assert "CROP_NOT_DETECTED" not in codes
    assert "CLAIM_UNDERSTATES" not in codes and "CLAIM_OVERSTATES" not in codes
    note = result.data_quality_note or ""
    assert "INSUFFICIENT EVIDENCE: NEEDS HUMAN REVIEW" in note
    assert "insufficient evidence for scoring" in note
    assert "SAR shown as context only" in note
    sar = [i for i in result.indicators if i.provenance.get("source") == "Sentinel-1 GRD"][0]
    assert sar.value == -11.98
    assert sar.anomaly is None
    assert sar.stress is None
    assert sar.type == "context"
    assert sar.provenance["vv_db"] == -11.98 and sar.provenance["vh_db"] == -19.87
    assert sar.provenance["sar_valid"] is True
    assert sar.provenance["calibration_applied"] is True
    assert sar.provenance["evidence_role"] == ("SAR context only (no SAR baseline; absolute sigma0 not scored)")
    sar_note = sar.note or ""
    assert "VV=-11.98 dB" in sar_note and "VH=-19.87 dB" in sar_note
    assert "S1D_IW_GRDH_1SDV_20260901T005430_004377_008165" in sar_note
    assert "2026-07-10" in sar_note
    assert "absolute sigma0 not scored" in sar_note


def test_real_sar_near_noise_floor_is_unreliable_not_loss_signal(monkeypatch):
    """VV near/below the noise floor: marked UNRELIABLE with no value/anomaly/
    stress; with NDVI invalid too the result is INSUFFICIENT EVIDENCE, never a
    loss signal."""
    import app.main as main_module
    from app.adapters.base import StatResult
    from app.schema import ClaimInput

    class FakeS2:
        def compute_statistic(self, geometry, start, end):
            return StatResult(
                value=0.05,
                provenance={"source": "Sentinel-2 L2A", "clear_fraction": 0.0},
                quality="poor",
                note="cloud_fraction=1.000; no cloud-free pixels",
            )

        def compute_baseline_ndvi(self):
            return 0.55

    class FakeOutOfRangeS1:
        live = True

        def compute_statistic(self, geometry, start, end):
            return StatResult(
                value=-23.5,  # near/below noise floor -> unreliable
                provenance={
                    "source": "Sentinel-1 GRD",
                    "adapter": "sentinel1-cog",
                    "item_id": "S1D_IW_GRDH_1SDV_20260901T005430_004377_008165",
                    "acquisition_date": "2026-07-10",
                    "vv_db": -23.5,
                    "vh_db": -26.0,
                    "vv_valid": False,
                    "vh_valid": False,
                    "sar_valid": False,
                    "calibration_applied": True,
                    "weaker_source": True,
                    "vv_noise_floor_db": -22.0,
                    "vv_reliability_threshold_db": -19.0,
                },
                quality="poor",
                note=(
                    "sigma0 VV=-23.5 dB, VH=-26.0 dB; UNRELIABLE: near or below the noise "
                    "floor; INVALID, never a loss signal"
                ),
            )

    real_get_adapter = main_module.get_adapter
    monkeypatch.setattr(
        main_module,
        "get_adapter",
        lambda name: FakeS2()
        if name == "sentinel2"
        else (FakeOutOfRangeS1() if name == "sentinel1" else real_get_adapter(name)),
    )
    claim = ClaimInput(
        claim_id="SYNTHETIC-CLAIM-0001",
        plot_id="SYNTHETIC-PLOT-0001",
        geometry={"type": "Point", "coordinates": [74.5, 18.5]},
        crop="soybean",
        season="kharif",
        claimed_loss_pct=60.0,
        taluka="SOLAPUR",
        village="SYNTHETIC-VILLAGE-01",
        district="SOLAPUR",
        claim_date="2026-07-15",
    )
    result = main_module.score_claim(claim)
    assert result.evidence_stress_index is None
    assert result.evidence_status == "INSUFFICIENT EVIDENCE: NEEDS HUMAN REVIEW"
    assert result.flagged is False
    assert result.confidence == "low"
    assert result.review_priority == "high"
    codes = {c.code for c in result.reason_codes}
    assert "INSUFFICIENT_EVIDENCE" in codes
    assert "CROP_NOT_DETECTED" not in codes
    assert "CLAIM_UNDERSTATES" not in codes and "CLAIM_OVERSTATES" not in codes
    sar = [i for i in result.indicators if i.provenance.get("source") == "Sentinel-1 GRD"][0]
    assert sar.value is None
    assert sar.anomaly is None
    assert sar.stress is None
    assert sar.type == "context"
    assert sar.quality == "poor"
    assert (sar.note or "").startswith("SAR UNRELIABLE:")
    assert "near or below the noise floor" in (sar.note or "")
    assert "never a loss signal" in (sar.note or "")
    assert "VV=-23.5 dB" in (sar.note or "") and "VH=-26.0 dB" in (sar.note or "")
    assert sar.provenance["sar_valid"] is False


def test_claim_overstates_label_is_review_prompt(monkeypatch):
    """CLAIM_OVERSTATES wording is 'Evidence does not support the stated loss'
    (a prompt for human review, never a rejection) in API output."""
    claim = {
        "claim_id": "SYNTHETIC-CLAIM-0001",
        "plot_id": "SYNTHETIC-PLOT-001",
        "geometry": {"type": "Point", "coordinates": [74.5, 18.5]},
        "crop": "soybean",
        "season": "kharif",
        "claimed_loss_pct": 60.0,
        "taluka": "SOLAPUR",
        "village": "SYNTHETIC-VILLAGE",
        "district": "SOLAPUR",
        "claim_date": "2026-07-15",
    }
    r = client.post("/score", json=claim)
    assert r.status_code == 200
    over = [c for c in r.json()["reason_codes"] if c["code"] == "CLAIM_OVERSTATES"]
    # In offline mode NDVI is valid and gap is negative; check the label helper directly
    # and the dashboard i18n string (EN + MR), plus any API occurrence.
    from app.scoring import compute_reason_codes

    codes = compute_reason_codes(
        evidence_stress_index=0,
        claimed_loss_pct=60.0,
        crop_detected=True,
        cloud_fraction=0.0,
        ndvi_sar_conflict_flag=False,
        rainfall_deficit=False,
        soil_moisture_low=False,
    )
    c = [x for x in codes if x.code == "CLAIM_OVERSTATES"][0]
    assert c.label_en == "Evidence does not support the stated loss"
    assert c.label_mr == "पुरावा दाव्यातील नुकसानीला समर्थन देत नाही"
    i18n = open("../dashboard/i18n.js", encoding="utf-8").read()
    assert "Evidence does not support the stated loss" in i18n
    assert "पुरावा दाव्यातील नुकसानीला समर्थन देत नाही" in i18n
    # The dashboard renders the API label from reason_codes; offline score uses EN label.
    for ch in over:
        assert ch["label_en"] == "Evidence does not support the stated loss"


def _age_claim():
    from app.schema import ClaimInput

    return ClaimInput(
        claim_id="SYNTHETIC-CLAIM-0001",
        plot_id="SYNTHETIC-PLOT-0001",
        geometry={"type": "Point", "coordinates": [74.5, 18.5]},
        crop="soybean",
        season="kharif",
        claimed_loss_pct=60.0,
        taluka="SOLAPUR",
        village="SYNTHETIC-VILLAGE-01",
        district="SOLAPUR",
        claim_date="2026-09-09",
    )


def test_scene_age_bands_cap_confidence_and_over_30_is_context_only(monkeypatch):
    import app.main as main_module
    from app.adapters.base import StatResult

    class FakeS2:
        def __init__(self, scene_date):
            self.scene_date = scene_date

        def compute_statistic(self, geometry, start, end):
            age = (date.fromisoformat("2026-09-09") - date.fromisoformat(self.scene_date)).days
            return StatResult(
                value=0.60,
                provenance={
                    "source": "Sentinel-2 L2A",
                    "adapter": "sentinel2-cog",
                    "acquisition_date": self.scene_date,
                    "scene_age_days": age,
                    "clear_fraction": 1.0,
                },
                quality="good",
                note="cloud_fraction=0.000; clear_fraction=1.000",
            )

        def compute_baseline_ndvi(self):
            return 0.55

    real_get_adapter = main_module.get_adapter
    real_confidence = main_module.compute_confidence
    monkeypatch.setattr(main_module, "compute_confidence", lambda **kw: "high")
    peers = [
        {
            "claim_id": f"P{i}",
            "crop": "soybean",
            "season": "kharif",
            "village": "SYNTHETIC-VILLAGE-01",
            "taluka": "SOLAPUR",
            "stress_outcome": 0.5,
        }
        for i in range(10)
    ]
    cases = [
        ("2026-09-05", 4, "0-10d", "high", "SCORED", False),
        ("2026-08-25", 15, "11-20d", "medium", "SCORED", False),
        ("2026-08-15", 25, "21-30d", "low", "SCORED", True),
    ]
    try:
        for scene_date, age, band, conf, queue, stale in cases:
            monkeypatch.setattr(
                main_module,
                "get_adapter",
                lambda name, _d=scene_date: FakeS2(_d) if name == "sentinel2" else real_get_adapter(name),
            )
            res = main_module.score_claim(_age_claim(), peer_group=peers)
            assert res.ndvi_scene_age_days == age
            assert res.ndvi_scene_age_band == band
            assert res.confidence == conf
            assert res.queue == queue
            codes = {c.code for c in res.reason_codes}
            assert ("SCENE_AGE_STALE" in codes) is stale
            assert res.evidence_stress_index is not None
        # Older than 30 days: context only, never scored -> NO_EVIDENCE.
        monkeypatch.setattr(
            main_module,
            "get_adapter",
            lambda name: FakeS2("2026-08-01") if name == "sentinel2" else real_get_adapter(name),
        )
        res = main_module.score_claim(_age_claim(), peer_group=peers)
        assert res.ndvi_scene_age_days == 39
        assert res.ndvi_scene_age_band == "over-30d"
        assert res.queue == "NO_EVIDENCE"
        assert res.no_evidence_reason == "CLOUD_OR_INSUFFICIENT_EVIDENCE"
        assert res.evidence_stress_index is None
        assert res.peer_percentile is None
        assert res.evidence_status == "INSUFFICIENT EVIDENCE: NEEDS HUMAN REVIEW"
        ndvi = next(i for i in res.indicators if i.name == "ndvi_anomaly")
        assert ndvi.type == "context"
        assert ndvi.stress is None
        assert ndvi.provenance["ndvi_valid"] is False
        assert "SCENE_AGE_STALE" not in {c.code for c in res.reason_codes}
    finally:
        monkeypatch.setattr(main_module, "compute_confidence", real_confidence)


def test_null_percentile_when_no_valid_peers_e2e(monkeypatch):
    import app.main as main_module
    from app.adapters.base import StatResult

    class FakeS2:
        def compute_statistic(self, geometry, start, end):
            return StatResult(
                value=0.60,
                provenance={
                    "source": "Sentinel-2 L2A",
                    "acquisition_date": "2026-09-05",
                    "scene_age_days": 4,
                    "clear_fraction": 1.0,
                },
                quality="good",
                note="cloud_fraction=0.000",
            )

        def compute_baseline_ndvi(self):
            return 0.55

    real_get_adapter = main_module.get_adapter
    monkeypatch.setattr(
        main_module,
        "get_adapter",
        lambda name: FakeS2() if name == "sentinel2" else real_get_adapter(name),
    )
    try:
        res = main_module.score_claim(_age_claim(), peer_group=[])
    finally:
        pass
    assert res.queue == "SCORED"
    assert res.no_evidence_reason is None
    assert res.evidence_stress_index is not None
    assert res.peer_percentile is None
    assert res.flagged is False
    assert res.confidence == "low"


def test_low_vegetation_crop_not_detected_is_no_evidence(monkeypatch):
    """Valid NDVI at or below 0.3 cannot confirm a crop: CROP_NOT_DETECTED is
    not stress evidence -> ESI null, no claim-direction code, percentile null,
    queue NO_EVIDENCE, exact note text."""
    import app.main as main_module
    from app.adapters.base import StatResult

    class FakeS2:
        def compute_statistic(self, geometry, start, end):
            return StatResult(
                value=0.2856,
                provenance={
                    "source": "Sentinel-2 L2A",
                    "acquisition_date": "2026-09-05",
                    "scene_age_days": 4,
                    "clear_fraction": 1.0,
                },
                quality="good",
                note="cloud_fraction=0.000",
            )

        def compute_baseline_ndvi(self):
            return 0.55

    real_get_adapter = main_module.get_adapter
    monkeypatch.setattr(
        main_module,
        "get_adapter",
        lambda name: FakeS2() if name == "sentinel2" else real_get_adapter(name),
    )
    peers = [
        {
            "claim_id": f"P{i}",
            "crop": "soybean",
            "season": "kharif",
            "village": "SYNTHETIC-VILLAGE-01",
            "taluka": "SOLAPUR",
            "stress_outcome": 0.5,
        }
        for i in range(10)
    ]
    res = main_module.score_claim(_age_claim(), peer_group=peers)
    assert res.evidence_stress_index is None
    assert res.peer_percentile is None
    assert res.flagged is False
    assert res.confidence == "low"
    assert res.review_priority == "high"
    assert res.queue == "NO_EVIDENCE"
    assert res.no_evidence_reason == "LOW_VEGETATION"
    assert res.evidence_status == "INSUFFICIENT EVIDENCE: NEEDS HUMAN REVIEW"
    codes = {c.code for c in res.reason_codes}
    assert "CROP_NOT_DETECTED" in codes
    assert "SUPPORTS_CLAIM" not in codes
    assert "CLAIM_OVERSTATES" not in codes
    assert "CLAIM_UNDERSTATES" not in codes
    cp = next(i for i in res.indicators if i.name == "crop_presence")
    assert cp.stress is None
    assert cp.provenance["crop_detected"] is False
    note = res.data_quality_note or ""
    assert (
        "vegetation too low to confirm a crop; cause ambiguous (failed crop, fallow, late sowing, mask error)"
    ) in note
    assert "INSUFFICIENT EVIDENCE: NEEDS HUMAN REVIEW" in note


def test_config_has_breakpoints_and_no_secrets():
    r = client.get("/config")
    data = r.json()
    assert data["RAINFALL_BREAKPOINTS"] == [0.1, 0.3, 0.5]
    assert data["SOIL_MOISTURE_BREAKPOINTS"] == [0.05, 0.1, 0.15]
    assert all("SECRET" not in k.upper() and "KEY" not in k.upper() for k in data)
