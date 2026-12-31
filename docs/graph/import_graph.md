# Python import graph (backend/app)

Generated 2026-12-31 by `scripts/import_graph.py` (stdlib `ast`, no network).

- Modules: 29
- Internal import edges: 74
- Unresolved imports: 0

## Graph (mermaid)

```mermaid
flowchart LR
  m0["app"]
  m1["app.adapters"]
  m2["app.adapters.base"]
  m3["app.adapters.chirps"]
  m4["app.adapters.chirps_live"]
  m5["app.adapters.era5"]
  m6["app.adapters.geo"]
  m7["app.adapters.http"]
  m8["app.adapters.nisar"]
  m9["app.adapters.sentinel1"]
  m10["app.adapters.sentinel1_cog"]
  m11["app.adapters.sentinel2"]
  m12["app.adapters.sentinel2_cog"]
  m13["app.adapters.sentinel2_live"]
  m14["app.adapters.sentinel2_statistical"]
  m15["app.deps"]
  m16["app.export"]
  m17["app.indicators"]
  m18["app.main"]
  m19["app.schema"]
  m20["app.scoring"]
  m21["app.tools"]
  m22["app.tools.chirps_normal"]
  m23["app.tools.live_check_s2"]
  m24["app.tools.s2_baseline_build"]
  m25["app.tools.s2_cog_check"]
  m26["app.tools.s2_route_compare"]
  m27["app.tools.worldcover_mask"]
  m28["app.validation"]
  m0 --> m18
  m1 --> m2
  m1 --> m3
  m1 --> m4
  m1 --> m5
  m1 --> m8
  m1 --> m9
  m1 --> m10
  m1 --> m11
  m1 --> m12
  m1 --> m13
  m1 --> m14
  m1 --> m15
  m3 --> m2
  m4 --> m2
  m4 --> m3
  m4 --> m6
  m4 --> m7
  m4 --> m15
  m5 --> m2
  m7 --> m15
  m8 --> m2
  m9 --> m2
  m10 --> m2
  m10 --> m6
  m10 --> m7
  m10 --> m9
  m10 --> m15
  m11 --> m2
  m12 --> m2
  m12 --> m6
  m12 --> m7
  m12 --> m11
  m12 --> m13
  m12 --> m15
  m13 --> m2
  m13 --> m6
  m13 --> m7
  m13 --> m11
  m13 --> m15
  m14 --> m2
  m14 --> m7
  m14 --> m11
  m14 --> m15
  m16 --> m18
  m16 --> m19
  m17 --> m15
  m17 --> m19
  m18 --> m1
  m18 --> m11
  m18 --> m15
  m18 --> m17
  m18 --> m19
  m18 --> m20
  m18 --> m28
  m20 --> m15
  m20 --> m19
  m22 --> m4
  m22 --> m15
  m23 --> m7
  m23 --> m13
  m23 --> m15
  m24 --> m4
  m24 --> m11
  m24 --> m12
  m24 --> m13
  m24 --> m15
  m24 --> m27
  m25 --> m12
  m26 --> m12
  m26 --> m13
  m27 --> m7
  m27 --> m24
  m28 --> m19
```

## Modules, internal imports, imported by, external imports

| Module | Path | Imports (internal) | Imported by | External top-level |
|---|---|---|---|---|
| `app` | `backend/app/__init__.py` | app.main | - | - |
| `app.adapters` | `backend/app/adapters/__init__.py` | app.adapters.base, app.adapters.chirps, app.adapters.chirps_live, app.adapters.era5, app.adapters.nisar, app.adapters.sentinel1, app.adapters.sentinel1_cog, app.adapters.sentinel2, app.adapters.sentinel2_cog, app.adapters.sentinel2_live, app.adapters.sentinel2_statistical, app.deps | app.main | __future__ |
| `app.adapters.base` | `backend/app/adapters/base.py` | - | app.adapters, app.adapters.chirps, app.adapters.chirps_live, app.adapters.era5, app.adapters.nisar, app.adapters.sentinel1, app.adapters.sentinel1_cog, app.adapters.sentinel2, app.adapters.sentinel2_cog, app.adapters.sentinel2_live, app.adapters.sentinel2_statistical | __future__, abc, dataclasses, datetime, numpy, os, pathlib, typing |
| `app.adapters.chirps` | `backend/app/adapters/chirps.py` | app.adapters.base | app.adapters, app.adapters.chirps_live | __future__, datetime, numpy, typing |
| `app.adapters.chirps_live` | `backend/app/adapters/chirps_live.py` | app.adapters.base, app.adapters.chirps, app.adapters.geo, app.adapters.http, app.deps | app.adapters, app.tools.chirps_normal, app.tools.s2_baseline_build | __future__, calendar, concurrent, contextlib, dataclasses, datetime, hashlib, json, math, numpy, pathlib, rasterio, threading, time, typing |
| `app.adapters.era5` | `backend/app/adapters/era5.py` | app.adapters.base | app.adapters | __future__, datetime, numpy, typing |
| `app.adapters.geo` | `backend/app/adapters/geo.py` | - | app.adapters.chirps_live, app.adapters.sentinel1_cog, app.adapters.sentinel2_cog, app.adapters.sentinel2_live | __future__, rasterio, typing |
| `app.adapters.http` | `backend/app/adapters/http.py` | app.deps | app.adapters.chirps_live, app.adapters.sentinel1_cog, app.adapters.sentinel2_cog, app.adapters.sentinel2_live, app.adapters.sentinel2_statistical, app.tools.live_check_s2, app.tools.worldcover_mask | __future__, hashlib, httpx, json, pathlib, time, typing, urllib |
| `app.adapters.nisar` | `backend/app/adapters/nisar.py` | app.adapters.base | app.adapters | __future__, datetime, numpy, typing |
| `app.adapters.sentinel1` | `backend/app/adapters/sentinel1.py` | app.adapters.base | app.adapters, app.adapters.sentinel1_cog | __future__, datetime, numpy, rasterio, typing |
| `app.adapters.sentinel1_cog` | `backend/app/adapters/sentinel1_cog.py` | app.adapters.base, app.adapters.geo, app.adapters.http, app.adapters.sentinel1, app.deps | app.adapters | __future__, datetime, hashlib, json, math, numpy, pathlib, rasterio, time, typing, xml |
| `app.adapters.sentinel2` | `backend/app/adapters/sentinel2.py` | app.adapters.base | app.adapters, app.adapters.sentinel2_cog, app.adapters.sentinel2_live, app.adapters.sentinel2_statistical, app.main, app.tools.s2_baseline_build | __future__, datetime, hashlib, numpy, pathlib, rasterio, shapely, typing |
| `app.adapters.sentinel2_cog` | `backend/app/adapters/sentinel2_cog.py` | app.adapters.base, app.adapters.geo, app.adapters.http, app.adapters.sentinel2, app.adapters.sentinel2_live, app.deps | app.adapters, app.tools.s2_baseline_build, app.tools.s2_cog_check, app.tools.s2_route_compare | __future__, affine, datetime, hashlib, json, numpy, pathlib, rasterio, time, typing |
| `app.adapters.sentinel2_live` | `backend/app/adapters/sentinel2_live.py` | app.adapters.base, app.adapters.geo, app.adapters.http, app.adapters.sentinel2, app.deps | app.adapters, app.adapters.sentinel2_cog, app.tools.live_check_s2, app.tools.s2_baseline_build, app.tools.s2_route_compare | __future__, datetime, hashlib, json, numpy, pathlib, rasterio, re, time, typing |
| `app.adapters.sentinel2_statistical` | `backend/app/adapters/sentinel2_statistical.py` | app.adapters.base, app.adapters.http, app.adapters.sentinel2, app.deps | app.adapters | __future__, datetime, hashlib, json, time, typing |
| `app.deps` | `backend/app/deps.py` | - | app.adapters, app.adapters.chirps_live, app.adapters.http, app.adapters.sentinel1_cog, app.adapters.sentinel2_cog, app.adapters.sentinel2_live, app.adapters.sentinel2_statistical, app.indicators, app.main, app.scoring, app.tools.chirps_normal, app.tools.live_check_s2, app.tools.s2_baseline_build | pydantic_settings |
| `app.export` | `backend/app/export.py` | app.main, app.schema | - | __future__, argparse, csv, json, pathlib |
| `app.indicators` | `backend/app/indicators/__init__.py` | app.deps, app.schema | app.main | __future__, datetime, json, numpy, typing |
| `app.main` | `backend/app/main.py` | app.adapters, app.adapters.sentinel2, app.deps, app.indicators, app.schema, app.scoring, app.validation | app, app.export | __future__, csv, datetime, fastapi, json, logging, numpy, pathlib |
| `app.schema` | `backend/app/schema.py` | - | app.export, app.indicators, app.main, app.scoring, app.validation | datetime, enum, pydantic, typing |
| `app.scoring` | `backend/app/scoring/__init__.py` | app.deps, app.schema | app.main | __future__ |
| `app.tools` | `backend/app/tools/__init__.py` | - | - | - |
| `app.tools.chirps_normal` | `backend/app/tools/chirps_normal.py` | app.adapters.chirps_live, app.deps | - | __future__, argparse, datetime, json, math, pathlib, sys, time, typing |
| `app.tools.live_check_s2` | `backend/app/tools/live_check_s2.py` | app.adapters.http, app.adapters.sentinel2_live, app.deps | - | __future__, argparse, datetime, json, pathlib, rasterio, sys, time, typing |
| `app.tools.s2_baseline_build` | `backend/app/tools/s2_baseline_build.py` | app.adapters.chirps_live, app.adapters.sentinel2, app.adapters.sentinel2_cog, app.adapters.sentinel2_live, app.deps, app.tools.worldcover_mask | app.tools.worldcover_mask | __future__, argparse, concurrent, datetime, json, math, numpy, pathlib, rasterio, time, typing |
| `app.tools.s2_cog_check` | `backend/app/tools/s2_cog_check.py` | app.adapters.sentinel2_cog | - | __future__, argparse, datetime, json, math, pathlib, sys, time, typing |
| `app.tools.s2_route_compare` | `backend/app/tools/s2_route_compare.py` | app.adapters.sentinel2_cog, app.adapters.sentinel2_live | - | __future__, argparse, datetime, json, sys |
| `app.tools.worldcover_mask` | `backend/app/tools/worldcover_mask.py` | app.adapters.http, app.tools.s2_baseline_build | app.tools.s2_baseline_build | __future__, httpx, json, numpy, pathlib, rasterio, time |
| `app.validation` | `backend/app/validation/__init__.py` | app.schema | app.main | __future__, dataclasses, typing |

## Unresolved / optional imports

- None

Notes:
- Edges are module-level imports found by AST; imports inside functions count too.
- `try/except` optional imports (rasterio, shapely) appear in the external column.
- `app.tools.*` are manual CLI tools, not imported by the API.
