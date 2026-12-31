# Free data routes, costs, and decisions

AetherField uses free and open public data routes. This document records the
routes, what was measured, what stays synthetic, and which options were not
adopted. No threshold was calibrated in the recorded work. The `0.3`
crop-presence threshold is a PILOT DEFAULT (not calibrated).

## 1. Rainfall: CHIRPS v3 (no key)

Official sources:
- CHIRPS v3 README: <https://data.chc.ucsb.edu/products/CHIRPS/v3.0/README-CHIRPSv3.0.txt>
- Daily readme: <https://data.chc.ucsb.edu/products/CHIRPS/v3.0/daily/readme.txt>
- CHC page: <https://chc.ucsb.edu/data/chirps3>
- FAQ: <https://wiki.chc.ucsb.edu/CHIRPS3_FAQ>

### What `rnl` means and why it is used

CHIRPS v3 is built at pentad and monthly steps from station data and CHIRP
satellite estimates. Daily values are not independent: each daily value takes
the pentad total and splits it across days using either:
- `rnl`: ECMWF ERA5 reanalysis daily precipitation (1981-present), or
- `sat`: NASA IMERG Late V07 daily precipitation (1998-present).

Both sum to the same pentad total. The adapter uses pentad totals for full
pentads and daily `rnl` only for days at window edges in a partial pentad.
`sat` is a fallback only when a final daily `rnl` value is not published yet.

### Product layout

Verified by directory listings on 2026-12-25 under
`https://data.chc.ucsb.edu/products/CHIRPS/v3.0/`:

| Product | Path | Format | Availability |
|---|---|---|---|
| Final pentad | `pentads/global/cogs/chirps-v3.0.YYYY.MM.P.cog` | COG, 512x512 blocks | Final monthly, about the third week of the next month |
| Preliminary pentad | `prelim/pentads/global/tifs/chirps-v3.0.YYYY.MM.P.tif` | GeoTIFF (not COG) | About 2 days after pentad end; replaced by final |
| Final daily rnl | `daily/final/rnl/cogs/YYYY/chirps-v3.0.rnl.YYYY.MM.DD.cog` | COG | With final monthly |
| Preliminary daily sat | `daily/prelim/sat/YYYY/chirps-v3.0.prelim.YYYY.MM.DD.tif` | GeoTIFF (not COG) | About 2 days lag; no preliminary rnl |
| Final monthly | `monthly/global/cogs/chirps-v3.0.YYYY.MM.cog` | COG | With final monthly |

Pentads: 6 per month. P1-P5 are 5 days each (1-5, 6-10, 11-15, 16-20, 21-25);
P6 is day 26 to month end. Global grid: EPSG:4326, 0.05 deg, float32, mm.

### Measured cost of the live adapter

At a Solapur-area point (18.5 N, 74.5 E), window 2026-06-15 to 2026-09-12
(90 days), final data:

| Run | Files read | HTTP GETs | Bytes downloaded | Time |
|---|---|---|---|---|
| Cold (empty cache) | 20 (17 pentads + 3 daily rnl) | 40 | 6.73 MiB (7,061,504 bytes), average 345 KiB/file | 54.8 s (46.8 s after a nodata fix) |
| Cached (same process) | 0 | 0 | 0 | 0.057 s |
| Cached (new adapter, same cache dir) | 0 | 0 | 0 | 0.020 s |

- Range reads fetch only the COG header and the block(s) covering the plot
  (0.2-0.45 MB per file), not the 18-23 MB full file. A full download of the
  same 20 files would be about 400 MB.
- A 10-day window cap was removed: pentads keep the file count low for long
  windows. A 1-year window is 72 pentads plus at most 8 edge days.
- Each clipped plot window is cached as an `.npz` file under `backend/.cache/`.
- Preliminary data sets `data_status` to `preliminary` or `mixed`, adds a
  note, and lowers quality to marginal. Preliminary files are full GeoTIFFs
  (about 11-15 MB each) and are a fallback only.
- Monthly COGs for Jun-Sep 2026 at the same point took 6.3 s and about 1.5 MB
  of range reads.

### Nodata bug fixed

CHIRPS v3 GeoTIFFs store fill as -9999.0 without a GDAL nodata tag. An earlier
adapter masked only `ds.nodata`, so fill could count as 0 mm. The fix masks
-9999.0, negative values, and non-finite values on read; any nodata pixel
inside the plot raises `ChirpsNoDataError` and falls back to the labelled stub
(never 0 mm, never a partial sum). Regression tests cover this.

A zero value is not always a bug. At (74.5 E, 18.5 N), August 2026 is 0.00 mm
in final pentad, preliminary pentad, daily rnl, and monthly files. In the
74-75 E, 18-19 N box the south-east part is 0 mm while the north-west reaches
20.9 mm. Ground truth is unknown without rain gauges; rainfall is context only.

### Climatology (1991-2020) and relative anomaly

- The normal uses the WMO period 1991-2020 (30 years), sampled at the centre
  of the canonical 0.05 deg CHIRPS pixel. Observation and normal use the same
  pixel.
- The normal is built from CHIRPS v3 itself (range reads), so the anomaly
  never compares absolute millimetres of different rainfall products.
- Minimum retained years default to 20. A positive normal below the floor
  (`CHIRPS_NORMAL_FLOOR_MM`, default 10 mm) uses the floor as denominator so
  a tiny normal cannot create a huge percentage anomaly.
- The anomaly is a fraction of the normal; rainfall breakpoints default to
  `[0.1, 0.3, 0.5]`.

## 2. Sentinel-2 and cropland mask

### Sentinel-2 COG route (live, no account)

- Source: Earth Search STAC (`https://earth-search.aws.element84.com/v1`),
  collection `sentinel-2-c1-l2a`; Sentinel-2 L2A COGs on AWS open data.
- Bands read: red (B04), NIR (B08), SCL. NDVI = (NIR - red) / (NIR + red).
- Clear pixels: SCL not in cloud/shadow/nodata classes. Cloud fraction is
  the fraction of non-clear pixels; clear fraction is 1 - cloud fraction.
- Processing baseline >= 5.00 uses the reflectance offset. Baseline check
  prevents mixed processing versions.
- Scene selection (default `S2_SCENE_PICKER=latest_clear`): use the latest
  clear scene for the plot inside `[claim - 30 days, claim]`, with at most 8
  candidate scenes per plot and a maximum scene age of 30 days. A scene older
  than 21 days gets `SCENE_AGE_STALE` and capped confidence.
- Boundary tiles 43QDA / 43QEA are checked to reject wrong-tile products.
- A CDSE OData route and a Statistical API route exist as options; the OData
  token/download path is not verified live. The Statistical API route is
  disabled by default and needs a Sentinel Hub OAuth client.

### Cropland mask: ESA WorldCover v200 class 40

- Built for two pilot talukas using 10 m WorldCover 2021 v200 map tiles
  (N18E072 for taluka A, N18E075 for taluka B) from the public ESA S3 bucket.
- Downloads are cached under `backend/.cache/worldcover/` and are not
  committed. The pilot outputs are in
  `backend/data/worldcover_cropland_pilot.json`.
- Reads class 40 (Cropland) at the 3x3 sample points around each plot and over
  the 1 ha plot square.
- Licence: CC BY 4.0. Attribution: © ESA WorldCover project 2021 / Contains
  modified Copernicus Sentinel data (2021) processed by ESA WorldCover
  consortium.
- Limits: static 2021 map; no crop type or season; 10 m resolution.

## 3. Multi-year NDVI baseline (pilot talukas)

Built with `app/tools/s2_baseline_build.py`; output
`backend/data/s2_baseline_c1.json`.

- Five sample plots per pilot taluka, 1 ha square (100 m x 100 m).
- Kharif window 06-15 to 09-12 each year, 2018-2025; Earth Search c1.
- Clear test: central 3x3 pixels (30 m), at least 50% clear; SCL masked
  classes {0, 1, 3, 8, 9, 10}.
- A year is retained when at least 4 distinct clear scene dates exist across
  the 5 pooled plots; the year value is the median of pooled clear
  observations. Baseline = median of retained year values (at least 3 years).
- Only cropland pixels (WorldCover class 40) are used.
- DOY matching is applied for the claim window (half-window default 15 days;
  at least 3 retained years, otherwise the whole-season baseline is used and
  disclosed).
- Failed STAC searches or reads are retried with backoff. A year that still
  fails is "missing", never "excluded", never pooled.

Baseline years actually used:

| Taluka | Retained years | Baseline median NDVI | Excluded years | Years absent from Earth Search c1 |
|---|---|---|---|---|
| taluka_A_43QDA | 2019, 2020, 2021, 2023, 2025 | 0.3912 | 2018 (3 clear dates), 2024 (3 clear dates) | 2022 (0 items; CDSE has 18) |
| taluka_B_43QEA | 2018, 2019, 2020, 2021, 2023, 2025 | 0.3450 | 2024 (3 clear dates) | 2022 (0 items; CDSE has 18) |

Distinct clear dates per year (minimum 4):
- Taluka A: 2018 = 3, 2019 = 5, 2020 = 6, 2021 = 4, 2022 = 0, 2023 = 10,
  2024 = 3, 2025 = 6.
- Taluka B: 2018 = 4, 2019 = 5, 2020 = 5, 2021 = 4, 2022 = 0, 2023 = 8,
  2024 = 3, 2025 = 5.

Options to fill gaps (not applied):
1. Use CDSE STAC `sentinel-2-l2a` for 2022 and other gaps. A second-source
   check found 18 CDSE items in the taluka A kharif window for 2022 and 18 for
   2024, matching Earth Search 2024.
2. Relax the 4-clear-date rule to 3. This would admit 2018 (A) and 2024
   (A and B), with a less stable annual median.
3. Widen the per-year window or pool talukas for a shared normal. This loses
   taluka specificity and is not crop-specific.
4. Add another optical source (for example Landsat 8/9) with a
   cross-calibration check.
5. Keep the current retained years and disclose the gaps (current default).

### Crop-presence threshold (PILOT DEFAULT)

`CROP_PRESENCE_MIN_NDVI = 0.3` is a PILOT DEFAULT, not calibrated. A valid NDVI
at or below it gives `CROP_NOT_DETECTED` and `NO_EVIDENCE` (no stress, no claim
direction, excluded from peer pools). The dashboard sub-reason is "Low
vegetation: inspect" (sorted first). Other no-evidence rows are "Cloud or
insufficient evidence".

Diagnostic `scripts/diagnostics/crop_threshold_fraction.py`: fraction of clear
baseline cropland 3x3 pixels below 0.3 per taluka and year (5 plots, kharif
06-15 to 09-12, whole season window; pooled):

| Year | Taluka A | A pixels (<0.3 / total) | Taluka B | B pixels (<0.3 / total) |
|---|---|---|---|---|
| 2018 | 0.4603 | 29 / 63 | 0.6939 | 34 / 49 |
| 2019 | 0.6923 | 81 / 117 | 0.8537 | 70 / 82 |
| 2020 | 0.3419 | 40 / 117 | 0.2857 | 20 / 70 |
| 2021 | 0.2500 | 9 / 36 | 0.2063 | 13 / 63 |
| 2022 | n/a | 0 / 0 | n/a | 0 / 0 |
| 2023 | 0.4718 | 67 / 142 | 0.4416 | 68 / 154 |
| 2024 | 0.6944 | 25 / 36 | 0.0345 | 1 / 29 |
| 2025 | 0.2540 | 32 / 126 | 0.3333 | 21 / 63 |

This is a small sample (up to 154 clear cropland pixel observations per
taluka-year), not a whole-taluka cropland map. NDVI below 0.3 occurs in normal
baseline years, so the threshold can mark real cropland as `CROP_NOT_DETECTED`.
It remains a pilot default. Stage 3 tasks (date-matched fraction and CHIRPS
comparison) are in `docs/DECISIONS.md`.

## 4. Sentinel-1 SAR route (context only)

### Route decision and access

- Primary free route: Sentinel-1 GRD from Planetary Computer (`sentinel-1-grd`
  STAC collection), read as COGs with an anonymous SAS token. No account is
  needed. Docs: <https://planetarycomputer.microsoft.com/docs/concepts/sas/>.
- Sentinel-1 RTC on Planetary Computer (`sentinel-1-rtc`) was tested in a
  diagnostic only; it is not wired into adapters or scoring.
- Polarisation: VV for backscatter context; VH is also read for noise checks.
- Absolute backscatter is never scored because there is no SAR baseline. SAR
  is shown as context only. Invalid NDVI means insufficient evidence, not a
  SAR score.

### Method

- Candidate: latest GRD scene on or before the claim date within the lookback
  window (default 12 days).
- Read a small window around the plot, apply speckle reduction (median over a
  default 5x5 window) to linear sigma0, and convert to dB.
- Calibration and noise removal use ESA annotation XML: calibration LUT and
  noise LUT. If noise subtraction is unavailable, backscatter is marked
  unreliable.
- Noise-floor rule: documented NESZ is -22 dB. Floor is the larger of -22 dB
  and the calibrated noise LUT at the pixel. A guard band of +3 dB (pilot
  default, not an ESA figure) marks values as UNRELIABLE; such values are not
  loss signals. VH near the floor is ignored in favour of VV, for example.
- Output is labelled context; no stress value is produced.

### Measured GRD cost

A recorded read at the pilot area used COG range reads only and kept the
download to a few MB; exact bytes and timings depend on the window size.
Diagnostics record range-read bytes and seconds when run with `--live`.

### RTC diagnostic (not wired)

Planetary Computer `sentinel-1-rtc` item
`S1D_IW_GRDH_1SDV_20260901T005430_20260901T005455_004377_008165_rtc` is
terrain-corrected gamma0 (linear power, float32; dB = 10*log10(value)), VV
only, 10 m pixel spacing, EPSG:32643.

| Plot | Window (px) | Range GETs | Bytes | Seconds | gamma0 median 5x5 (dB) | Water-edge shift vs WorldCover | vs OSM Ghod |
|---|---|---|---|---|---|---|---|
| TEST-A-02 | 768x768 | 4 | 5,144,550 | 13.69 | -7.33 | 2.24 px (22.4 m), F1 0.455 at -16 dB | 1.0-2.24 px (10-22.4 m), F1 0.30-0.40 |
| TEST-A-01 | 512x512 | 2 | 3,420,459 | 1.97 | -9.36 | 3.61 px (36.1 m), F1 0.774 at -16 dB | not in window |
| TEST-A-07 | 512x512 | 2 | 3,418,407 | 0.88 | -21.36 | 2.24 px (22.4 m), F1 0.814 at -16 dB | not in window |

Water-edge references: ESA WorldCover 2021 class 80 (all three plots) and
the OpenStreetMap Ghod river polygon way 290519928 (A-02 window). Offsets are
relative to the references, not an absolute accuracy measurement. Dark-water
thresholds -14, -15, and -16 dB are recorded in
`docs/diagnostics/stage0_results.json`.

## 5. Validity, date matching, and season rules

- Kharif crop window: 06-15 to 09-12. Rabi and other seasons use the crop
  calendar endpoint.
- Claim scene: latest clear scene in `[claim - 30 days, claim]`; older than 30
  days is not used for outcome evidence. A 21-30 day old scene is usable with
  `SCENE_AGE_STALE` and capped confidence.
- NDVI valid requires clear fraction >= 0.50 (pilot default, same as the
  baseline clear test).
- Date-matched baseline: baseline scenes within +/- 15 days of the claim
  scene DOY, with at least 3 retained years; otherwise the whole-season
  baseline is used and disclosed.
- `NO_EVIDENCE` includes invalid NDVI and `CROP_NOT_DETECTED`. Both are
  excluded from the ranked queue and peer pools.
- Peer group: same crop x village x season; widened to taluka when below 10
  claims. The claim itself and plots without outcome stress are excluded.

## 6. Other options not selected

- ERA5-Land via CDS API: free with account and terms acceptance; used for
  soil-moisture context only. A direct CDS call needs user credentials.
- NISAR L4 soil moisture via Bhoonidhi: registration required; beta product;
  adapter exists but is not verified live.
- Commercial or paid APIs: not used.
- Basemap tiles: not used; the dashboard map is offline and local.
- SAR baseline: not built. A future baseline must handle acquisition geometry,
  terrain, and calibration; absolute sigma0 is not a substitute.
