# Recorded fixtures (offline tests; no test uses the network)

| File | What it is | Recorded | Source / licence |
|---|---|---|---|
| `chirps_v3_rnl_2026-07-15_solapur_window.tif` | 12 x 12 px window (74.3-74.9 E, 18.3-18.9 N), clipped from the daily CHIRPS v3.0 `rnl` GeoTIFF for 2026-07-15; CRS EPSG:4326, 0.05 deg, float32 mm; values are 0.0 mm on that day in this window | 2026-12-25 | `https://data.chc.ucsb.edu/products/CHIRPS/v3.0/daily/final/rnl/2026/chirps-v3.0.rnl.2026.07.15.tif` - CHIRPS v3.0, Climate Hazards Center, UC Santa Barbara (CC BY 4.0; see `docs/LICENSES.md`) |
| `cdse_stac_s2_search_solapur_2026-07.json` | Recorded STAC API response for `POST https://stac.dataspace.copernicus.eu/v1/search` (collection `sentinel-2-l2a`, bbox 74.5/18.5, 2026-07-10 to 2026-07-20). Properties trimmed to the fields the adapter uses, assets limited to `B04_10m`, `B08_10m`, `SCL_20m` (with `alternate.https.href`), links removed | 2026-12-25 | Copernicus Data Space Ecosystem STAC API - Sentinel-2 L2A, free and open Copernicus data (attribution required) |
| `cdse_statistical_ndvi_sample.json` | Recorded Sentinel Hub Statistical API NDVI response sample | 2026-12-26 | Copernicus Data Space Ecosystem Sentinel Hub - Copernicus Sentinel data (attribution required) |
| `s1_pc_stac_item.json` | Planetary Computer STAC item `S1D_IW_GRDH_1SDV_20260901T005430_20260901T005455_004377_008165` (2026-09-01, IW, VV/VH, descending, EPSG:4326 GCPs); all asset hrefs kept | 2026-12-29 | Planetary Computer STAC `sentinel-1-grd`, Copernicus Sentinel data, free and open (attribution required) |
| `s1_gcps.json` | 210 GCPs `[row, col, lon, lat, z]` of the VV/VH GRD COG for the same item | 2026-12-29 | Same as above |
| `s1_plot_window_dn.json` | Recorded 5x5 uint16 amplitude DN windows (VV and VH) around (74.50 E, 18.50 N), row 4021 / col 12306, with the pixel and window metadata | 2026-12-29 | Same as above |
| `s1_calibration_vv.xml`, `s1_calibration_vh.xml` | Trimmed ESA calibration XML: the two `calibrationVector` entries nearest the plot line (full 640-pixel LUT arrays) | 2026-12-29 | ESA Sentinel-1 calibration annotation from the same item, Copernicus Sentinel data |
| `s1_noise_vv.xml`, `s1_noise_vh.xml` | Trimmed ESA noise XML: the `noiseRangeVector` nearest the plot line and the `noiseAzimuthVector` swath that contains the pixel (full LUT arrays) | 2026-12-29 | ESA Sentinel-1 noise annotation from the same item, Copernicus Sentinel data |
| `s2_latest_clear_a02_a03_a09.json` | Recorded Earth Search `sentinel-2-c1-l2a` candidates in `2026-08-10..2026-09-09` with scene IDs, datetimes, cloud cover and SCL pixel values/clear fractions at TEST points A-02, A-03, A-09 | 2026-12-31 | Earth Search STAC + Sentinel-2 L2A COGs (Copernicus Sentinel data, free and open, attribution required) |

Notes:
- Sentinel-1 tests (`tests/unit/test_sentinel1_cog.py`) use the recorded fixtures with monkeypatched network methods only. The recorded scene gives VV -11.98 dB and VH -19.87 dB (5x5 median, calibration and noise removed). The calibrated noise LUT gives NESZ -28.23 dB (VV) and -27.84 dB (VH). Under the noise-floor rule the floor is -22 dB (documented NESZ) and the threshold is -19 dB. VV is reliable; VH -19.87 dB is UNRELIABLE because it is near the floor. VV is used.
- Tests never call the network. Band rasters for Sentinel-2 tests are small synthetic JPEG2000 files written to `tmp_path` (not committed). HTTP is mocked with `httpx.MockTransport`.
- The Sentinel-2 asset download/token path is not verified against the live CDSE service.
