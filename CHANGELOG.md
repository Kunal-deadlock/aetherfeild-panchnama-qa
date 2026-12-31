# Changelog

All notable changes are listed here. This is a research prototype; versions
are not production releases.

## 0.1.0 - 2026-12-31

- Initial public research-prototype snapshot.
- FastAPI backend with `/score`, `/score/batch`, `/validate`, `/health`,
  `/crop-calendar`, `/config`, and local synthetic-data routes.
- Offline SYNTHETIC mode by default; optional live adapters for Sentinel-2,
  Sentinel-1 GRD context, CHIRPS v3 rainfall, and ERA5-Land soil moisture.
- Evidence stress index from baseline-backed Sentinel-2 NDVI anomaly, peer
  percentile, two-tailed flag rule, confidence, review priority, and EN/MR
  reason codes.
- NO_EVIDENCE queue with sub-reasons: low vegetation (`CROP_NOT_DETECTED`,
  shown first) and cloud/insufficient evidence.
- Local review dashboard (English and Marathi) with a vendored Leaflet map;
  it uses SYNTHETIC data and never approves or rejects a claim.
- Crop-presence threshold documented as a PILOT DEFAULT (`0.3`, not
  calibrated).
- Offline-by-default diagnostics and recorded results in
  `docs/diagnostics/stage0_results.json`.
- Pinned requirements, tests, lint/format configuration, and CI workflow.
