# Licences and attribution

This file lists third-party software and data used by AetherField. It is a
research prototype. No real claim data is included.

## Project licence

The project licence is a placeholder until the project owner selects one; see
`LICENSE`. No licence is granted for the project source code beyond applicable
law or written permission until that file is replaced.

## Software

| Component | Where | Licence | Notes |
|---|---|---|---|
| Leaflet 1.9.4 | `dashboard/leaflet/` | BSD-2-Clause | Full licence text in `dashboard/leaflet/LICENSE`; bundled locally, no CDN |
| FastAPI, Uvicorn, Pydantic, pydantic-settings | Python dependencies | MIT / BSD-3-Clause | See package metadata |
| NumPy, rasterio, GeoPandas, Shapely, pyproj, pyogrio | Python dependencies | BSD-style / MIT | See package metadata |
| pytest, httpx, ruff, pip-audit | Development dependencies | MIT / BSD / Apache-2.0 | See package metadata |

Dependencies are pinned in `requirements.txt`. All are free and open-source
tools; no paid service is required for offline mode.

## Data sources

| Source | Use in AetherField | Licence / terms | Attribution |
|---|---|---|---|
| Copernicus Sentinel-2 L2A (Earth Search STAC / AWS COGs; CDSE STAC / OData) | NDVI outcome evidence and multi-year baseline (live mode) | Copernicus data, free and open; attribution required | Contains modified Copernicus Sentinel data (year of acquisition) |
| Copernicus Sentinel-1 GRD (Planetary Computer STAC / COGs) | SAR context only; diagnostics | Copernicus data, free and open; attribution required | Contains modified Copernicus Sentinel data (year of acquisition) |
| CHIRPS v3.0 (Climate Hazards Center, UC Santa Barbara) | Rainfall amount, 1991-2020 normal, relative anomaly | CC BY 4.0 | © Climate Hazards Center, UC Santa Barbara; CHIRPS v3.0 |
| ERA5-Land (Copernicus Climate Change Service, CDS API) | Soil-moisture context | Copernicus Climate Change Service licence; attribution and terms acceptance required | Contains modified Copernicus Climate Change Service information (year) |
| NISAR L4 soil moisture (Bhoonidhi / NRSC) | Optional beta adapter; not bundled | Agency terms; registration required | Not included as data; see Bhoonidhi terms |
| ESA WorldCover 2021 v200 | Cropland mask (class 40) for pilot plots and baseline; class 80 water in one diagnostic | CC BY 4.0 | © ESA WorldCover project 2021 / Contains modified Copernicus Sentinel data (2021) processed by ESA WorldCover consortium |
| OpenStreetMap | Ghod river polygon reference in one optional diagnostic | Open Database Licence (ODbL) | © OpenStreetMap contributors |
| Natural Earth / country borders | Not used | — | Not bundled |

Notes:
- The Sentinel-2 c1 collection on Earth Search is free and needs no account;
  the CDSE OData route needs a free CDSE account for authentication.
- The Sentinel-1 GRD route uses a free anonymous SAS token from Planetary
  Computer; sentinel-1-rtc is evaluated only in an optional diagnostic, not
  wired into scoring.
- CHIRPS v3.0 uses pentad totals where possible and daily `rnl` only for
  partial pentads at window edges.
- The WorldCover mask is a static 2021 map. It is not crop-specific and not
  season-specific.
- Live adapters fall back to SYNTHETIC sample rasters on failure. SYNTHETIC
  data is fictional and has no third-party licence.

## Recorded fixtures

`backend/tests/fixtures/` contains small recorded responses and clipped
windows used only for offline tests. Sources and recording dates are listed in
`backend/tests/fixtures/README.md`. Attribution follows the source above.

## No endorsement

Use of these data sources and libraries does not imply endorsement by ESA,
the Copernicus programme, ISRO/NRSC, the Climate Hazards Center, ESA
WorldCover, OpenStreetMap contributors, or the maintainers of Leaflet.
