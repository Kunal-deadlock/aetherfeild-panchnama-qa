# Architecture

AetherField is a local, single-user research prototype. It scores drought
crop-loss claims for human review and never approves or rejects a claim. The
API binds to `127.0.0.1`, returns no geometry, and keeps identifying farm
geometry in local files only.

## Components

| Path | Purpose |
|---|---|
| `backend/app/main.py` | FastAPI app, request validation, scoring pipeline, routes, static dashboard serving, `/local-data/` allowlist |
| `backend/app/schema.py` | Pydantic input/output models |
| `backend/app/deps.py` | Settings and pilot-default thresholds (environment variables / `.env`) |
| `backend/app/indicators/` | NDVI anomaly, crop presence, rainfall, soil moisture, SAR context, peer percentile |
| `backend/app/scoring/` | Evidence stress index, flag rule, confidence, review priority, reason codes |
| `backend/app/adapters/` | Offline SYNTHETIC adapters and optional live adapters (Sentinel-2, Sentinel-1, CHIRPS, ERA5-Land, NISAR), shared HTTP cache/retry layer |
| `backend/app/validation/` | Field re-check agreement, precision, recall |
| `backend/app/tools/` | Local CLI tools for baselines, crop masks, CHIRPS normals, and live checks |
| `backend/app/export.py` | Local CSV/GeoJSON export helper |
| `backend/data/` | SYNTHETIC claims, sample rasters, pilot baseline and crop-mask JSON (no real claim data) |
| `backend/tests/` | Unit and API tests with recorded fixtures; no network |
| `dashboard/` | Local static dashboard (HTML/CSS/JS + vendored Leaflet), English and Marathi |
| `scripts/import_graph.py` | Import graph generator (stdlib only, offline) |
| `scripts/diagnostics/` | Offline-by-default diagnostics with `--live` opt-in |
| `docs/` | Architecture, decisions, data alternatives, licences, graph, recorded results |

## Pipeline

1. Validate the claim (`ClaimInput`): claim ID, plot ID, point geometry, crop,
   season, claimed loss percent, taluka, village, district, claim date.
2. For each indicator, call the configured adapter. With `ADAPTER_MODE=offline`
   (default), adapters load `backend/data/samples/SYNTHETIC_*_sample.npy`.
   With `ADAPTER_MODE=live`, live adapters fetch public data and fall back to a
   labelled SYNTHETIC stub if a fetch fails.
3. Compute indicator values, stress (0-1), quality, and provenance.
4. Compute the evidence stress index. Only baseline-backed NDVI can produce
   outcome stress.
5. Check validity and crop presence. Invalid NDVI or `CROP_NOT_DETECTED` gives
   `NO_EVIDENCE` with null outcome stress.
6. Compute peer percentile among valid outcome-scored peers (same crop,
   village, season; widened to taluka if the group is below the minimum size).
7. Apply the flag rule and set confidence, review priority, reason codes
   (English and Marathi), and the data-quality note.
8. Return the output without geometry.

The dashboard calls `/score/batch` for scores and reads geometry separately
from `/local-data/SYNTHETIC_claims.geojson`.

## API routes

| Route | Purpose |
|---|---|
| `GET /health` | Health check |
| `POST /score` | Score one claim |
| `POST /score/batch` | Score 1-500 claims |
| `POST /validate` | Score claims and compare flags with field re-checks; returns aggregate metrics only |
| `GET /crop-calendar` | Crop/season table |
| `GET /config` | Pilot-tuned thresholds and source notes |
| `GET /local-data/{filename}` | Allowlisted local synthetic files only: `SYNTHETIC_claims.geojson`, `SYNTHETIC_claims.csv` |
| `GET /dashboard/` | Local review dashboard |

Error handling: validation errors return field locations, type, and message
only; request bodies are not echoed. Unhandled errors return a generic 500
message and log only the exception class name.

## Key scoring rules

All thresholds are pilot defaults, not calibrated values. See `.env.example`
and `/config`.

- **NDVI validity:** `clear_fraction >= NDVI_MIN_CLEAR_FRACTION` (default
  0.50). Below this, NDVI is invalid and crop presence is not checked.
- **Evidence stress index:** `round(100 * stress_ndvi)` when NDVI is valid;
  otherwise `null`. Sentinel-1 has no baseline, so absolute backscatter is
  context only and never produces an outcome stress.
- **Insufficient evidence:** invalid NDVI gives `queue = "NO_EVIDENCE"`,
  `evidence_stress_index = null`, `flagged = false`, `confidence = "low"`,
  `review_priority = "high"`, `evidence_status = "INSUFFICIENT EVIDENCE:
  NEEDS HUMAN REVIEW"`, and `no_evidence_reason =
  "CLOUD_OR_INSUFFICIENT_EVIDENCE"`. The plot is excluded from peer pools and
  no claim-direction code is emitted.
- **Low vegetation:** when NDVI is valid but the plot NDVI is at or below
  `CROP_PRESENCE_MIN_NDVI` (default `0.3`, a PILOT DEFAULT), the result is
  `CROP_NOT_DETECTED` and `queue = "NO_EVIDENCE"` with
  `no_evidence_reason = "LOW_VEGETATION"`. It is not stress evidence, no
  claim-direction code is emitted, and the plot is excluded from peer pools.
  The dashboard shows this sub-reason as "Low vegetation: inspect" and sorts
  it first. Other no-evidence rows show "Cloud or insufficient evidence".
- **Peer percentile:** mid-rank percentile of the plot's outcome stress among
  valid outcome-scored peers: `100 * (lower + 0.5 * equal) / peers`, clamped
  to 0-100. A null percentile occurs when no valid peers exist.
- **Flag rule:** `gap = evidence_stress_index - claimed_loss_pct`.
  Flag when `|gap| >= GAP_THRESHOLD` (default 20) AND the peer percentile is
  in either tail (`<= 20` or `>= 80` by default). A null peer percentile is
  never flagged.
- **Confidence:** lowered by high cloud, NDVI/SAR conflict, small plots, beta
  data, or missing data.
- **Review priority:** high for a flagged low-confidence claim, medium for
  other flagged claims, low otherwise.
- **Rainfall and soil moisture:** context indicators. Their breakpoints are
  fractions of the CHIRPS normal and soil-moisture values, set in `.env`.

The baseline is taluka-level, cropland-masked, and not crop-specific. It uses
Sentinel-2 c1 scenes in the 06-15 to 09-12 window, a central 3x3 clear test,
at least four clear dates per year, and a median over at least three retained
years. See `backend/data/s2_baseline_c1.json` and
`docs/FREE_ALTERNATIVES.md`.

## Offline and live mode

`ADAPTER_MODE=offline` is the default and needs no network or credentials.
`ADAPTER_MODE=live` selects live adapters:

- **Sentinel-2 (`S2_LIVE_ROUTE=cog`):** Earth Search STAC + AWS COGs, no
  account. Latest-clear selection in the claim window, with a 30-day age cap.
- **Sentinel-1 GRD:** Planetary Computer STAC + COGs with an anonymous SAS
  token; VV/VH calibration and noise handling; context only.
- **CHIRPS v3.0:** public pentad/daily COGs, no key; rainfall anomaly against
  the CHIRPS 1991-2020 normal.
- **ERA5-Land:** Copernicus CDS API, account and terms acceptance required.
- **NISAR L4 soil moisture:** optional beta adapter; not verified live.
- **CDSE OData and Statistical API routes:** optional; the OData token path
  is not verified live.

Adapters share a local `.npz`/JSON cache under `backend/.cache/` (ignored by
git). Network calls retry with backoff and rate limiting. Any live failure
falls back to the labelled SYNTHETIC stub so the response remains explicit
about its data source.

## Dashboard

The dashboard is a static single-page app served at `/dashboard/` with local
assets only (no external URLs or basemap tiles). It loads claims from the
local allowlisted GeoJSON, scores them with `/score/batch`, and shows:

- map markers from local synthetic data;
- filters for taluka, village, season, crop, and confidence;
- `SCORED` and `NO_EVIDENCE` tabs, with the low-vegetation sub-reason first;
- a detail panel with indicators, reason codes, provenance, and data-quality
  note;
- local export buttons (CSV and GeoJSON; ASCII-safe CSV with a UTF-8 BOM for
  Marathi text);
- English and Marathi labels.

## Diagnostics and tests

Diagnostics under `scripts/diagnostics/` run offline by default using
recorded results or repository data. Live reads are opt-in with `--live`.
Recorded outputs are in `docs/diagnostics/stage0_results.json`.

Tests live in `backend/tests/unit/` and `backend/tests/e2e/`. They use local
fixtures in `backend/tests/fixtures/` and `httpx.MockTransport`; no test calls
the network. Run them from `backend/` with `python -m pytest -q`.

## Privacy and security

- No geometry in API responses. Geometry is identifying farm data.
- No `claimant_id` field anywhere.
- Local exports carry a SYNTHETIC label and a geometry warning.
- The server binds to `127.0.0.1` only.
- Secrets come from environment variables or `.env`, never source code.
- The `/local-data/` route is an explicit allowlist and blocks traversal.
