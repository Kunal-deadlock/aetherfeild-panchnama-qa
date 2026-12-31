# AetherField

![Status: research prototype](https://img.shields.io/badge/status-research%20prototype-orange)

AetherField is a research prototype that checks the evidence behind drought crop-loss claims (panchnamas) in Maharashtra, India, and flags claims for human review.

> **Not an official government, ISRO, or ESA tool. It never approves or rejects a claim. It contains no real claim data.**

## What it does

- Scores a claim with a baseline-backed Sentinel-2 NDVI anomaly (the only outcome stress), plus rainfall, soil-moisture, and SAR context indicators.
- Compares a claim with its peer group (same crop, village, and season; widened to taluka when the group is small) and applies a two-tailed flag rule.
- Produces an evidence stress index, confidence, review priority, reason codes in English and Marathi, and a data-quality note.
- Separates claims with no usable outcome evidence into a `NO_EVIDENCE` queue. This queue shows a sub-reason: **Low vegetation: inspect** (shown first) or **Cloud or insufficient evidence**.
- Provides a local review dashboard with a map, filters, queue tabs, detail view, and local CSV/GeoJSON export.
- Validates flags against field re-check results with aggregate agreement, precision, and recall.
- Runs offline by default on SYNTHETIC data, with optional live adapters for public data sources.

## What it does NOT do

- It does not approve, reject, or sanction any claim. A flag is only a prompt for a human reviewer.
- It is not an official government, ISRO, or ESA product or decision system.
- It does not use real farmer, plot, claimant, or claim data. Sample claims and offline rasters are fictional (`SYNTHETIC_`).
- It does not score absolute Sentinel-1 backscatter as loss evidence. There is no SAR baseline yet; SAR is context only.
- It does not calibrate thresholds. Thresholds are pilot defaults, and the crop-presence gate has a known limitation (see below).
- It does not replace field inspection or become a production system without validation with real data and domain experts.

## Screenshot

![AetherField review dashboard using SYNTHETIC data](docs/images/dashboard.png)

The screenshot uses the offline **SYNTHETIC** dataset only. All claim IDs, plots, and values are fictional. See `docs/images/README.md`.

## Quickstart

Requirements: Python 3.11 or newer (tested with Python 3.14), a terminal, and a web browser. Offline mode needs no account or API key.

```bash
python -m venv .venv
source .venv/bin/activate          # Windows PowerShell: .venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
cp .env.example backend/.env       # optional; offline mode works without it
cd backend
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Open:

- Dashboard: <http://127.0.0.1:8000/dashboard/>
- API docs: <http://127.0.0.1:8000/docs>
- Health: <http://127.0.0.1:8000/health>

The server binds to `127.0.0.1` only. To use live data, edit `backend/.env` and set `ADAPTER_MODE=live`. Free routes need no account for Sentinel-2 COG, Sentinel-1 GRD, and CHIRPS; CDSE OData and ERA5-Land need credentials. Live adapters fall back to a labelled SYNTHETIC stub on failure.

### Tests and lint

```bash
cd backend && python -m pytest -q
ruff check backend scripts
ruff format --check backend scripts
```

No test touches the network. Recorded fixtures are listed in `backend/tests/fixtures/README.md`.

### Optional local export

```bash
cd backend
python -m app.export --claims data/SYNTHETIC_claims.csv --out exports
```

Exports stay local and are labelled SYNTHETIC. Do not share files that contain real geometry.

## Architecture

```mermaid
flowchart LR
    U[Reviewer] --> D[Local dashboard<br/>HTML/CSS/JS + Leaflet]
    D -->|POST /score/batch| A[FastAPI backend<br/>app.main]
    D -->|reads local synthetic geometry| G[SYNTHETIC_claims.geojson]
    A --> S[Scoring<br/>stress, percentile, flag, reason codes]
    A --> I[Indicators<br/>NDVI, rainfall, soil moisture, SAR context]
    I --> AD[Adapters]
    AD --> OFF[Offline SYNTHETIC samples<br/>default]
    AD --> LIVE[Optional live<br/>Sentinel-2, Sentinel-1, CHIRPS, ERA5-Land]
    A --> B[Baseline and crop mask<br/>pilot talukas]
    A --> V[Validation<br/>field re-checks]
```

See `docs/ARCHITECTURE.md` for the pipeline, API fields, scoring rules, and adapter routes. The Python import graph is in `docs/graph/import_graph.md`.

## Data sources and licences

| Source | Use | Access | Licence / attribution |
|---|---|---|---|
| Copernicus Sentinel-2 L2A | NDVI outcome evidence and baseline (live route) | Earth Search STAC + AWS COGs, no account | Copernicus Sentinel data, free and open, attribution required |
| Copernicus Sentinel-1 GRD | SAR context only | Planetary Computer STAC + COGs, anonymous SAS token | Copernicus Sentinel data, free and open, attribution required |
| CHIRPS v3.0 | Rainfall deficit context | Public COGs, no key | CC BY 4.0, Climate Hazards Center, UC Santa Barbara |
| ERA5-Land | Soil-moisture context | Copernicus CDS API, account required | Copernicus Climate Change Service licence; attribution and terms acceptance |
| NISAR L4 soil moisture | Optional beta adapter; not verified live | Bhoonidhi, registration required | Agency terms; not bundled |
| ESA WorldCover 2021 v200 | Cropland mask (class 40) for pilot plots | Public AWS S3 tiles | CC BY 4.0, © ESA WorldCover project 2021 / Contains modified Copernicus Sentinel data (2021) |
| OpenStreetMap | River polygon reference in one diagnostic | Overpass API | ODbL, © OpenStreetMap contributors |
| Leaflet 1.9.4 | Vendored dashboard map library | Local files | BSD-2-Clause; see `dashboard/leaflet/LICENSE` |

Full details are in `docs/LICENSES.md`. The project licence is a placeholder until the owner chooses one (`LICENSE`).

## Limitations

- CROP_NOT_DETECTED uses an uncalibrated absolute NDVI > 0.3 gate. In baseline years 21-85% of sampled cropland pixels fall below it over the whole season window; expect over-exclusion of normal cropland. Under review.
- All thresholds are pilot defaults, not calibrated values. They are listed in `/config` and `.env.example`.
- The NDVI baseline covers two pilot talukas with five sample plots each and some missing or excluded years (2022 is absent; 2018 for taluka A and 2024 for both talukas have too few clear dates).
- The baseline and crop mask are taluka-level, cropland-only, and not crop-specific. A 2021 static WorldCover mask is used.
- Offline mode uses SYNTHETIC sample rasters and claims. Its outputs test the pipeline only; they are not evidence.
- Live mode is only partly verified. The CDSE OData token/download path and NISAR adapter are not verified live. Live runs still use the local SYNTHETIC claims store for peers and fall back to synthetic baselines where no real baseline exists.
- The dashboard is a local single-user tool with no login, database, or audit trail. It never approves or rejects a claim.
- The crop-presence threshold and peer rules need calibration and field validation before any operational use. Stage 3 tasks are listed in `docs/DECISIONS.md`.
- Small sample sizes: diagnostics use five plots per taluka, and the below-0.3 pixel fractions are from 29 to 154 clear cropland pixel observations per taluka-year.

## Roadmap

- **Stage 3 (planned):** recompute the below-0.3 cropland fraction with scenes date-matched to the claim date; compare it with CHIRPS rainfall per taluka and year. Details are in `docs/DECISIONS.md`. The `0.3` threshold stays unchanged for now.
- Calibrate crop-presence and stress thresholds with field data and domain review.
- Fill baseline year gaps from a second Sentinel-2 source, with cross-checks.
- Verify the CDSE OData route and evaluate a SAR baseline before any SAR stress use.
- Evaluate with real claims only after data-sharing, privacy, and ethics approvals exist.
- Improve accessibility, export formats, and reviewer workflow based on user feedback.

## Documentation

- `docs/ARCHITECTURE.md` — components, pipeline, API, scoring rules, offline/live routes, tests.
- `docs/DECISIONS.md` — open Stage 3 tasks and threshold policy.
- `docs/FREE_ALTERNATIVES.md` — free data routes, measured costs, and decisions.
- `docs/LICENSES.md` — licences and attribution for data and third-party assets.
- `docs/diagnostics/stage0_results.json` — recorded diagnostic results.
- `docs/graph/import_graph.md` — Python module import graph.
- `CHANGELOG.md`, `CONTRIBUTING.md`, `SECURITY.md`, `NOTICE`.

## Disclaimers

AetherField is an independent research prototype. It is **not** an official tool of any government body, ISRO, ESA, or Copernicus. It never approves or rejects a claim; it only shows signals for human review. It contains no real claim data, and any real data used with it must follow applicable privacy, consent, and data-sharing rules. Remote-sensing and climate data are provided by their respective agencies under their own licences and without warranty. This prototype comes with no warranty of fitness for operational or legal use.

## Licence

The project licence is a placeholder until the owner selects one; see `LICENSE`. Third-party components and data keep their own licences; see `NOTICE` and `docs/LICENSES.md`.
