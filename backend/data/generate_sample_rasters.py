"""Generate SYNTHETIC offline sample rasters (.npy) for AetherField.

All rasters are SYNTHETIC / OFFLINE SAMPLE — fictional, for testing and the
dashboard/validation pipeline, not real earth-observation data.
"""

import os

import numpy as np

OUT = os.path.join(os.path.dirname(__file__), "samples")
os.makedirs(OUT, exist_ok=True)

# Sentinel-2: bands x H x W = [ndvi, scl]. SCL 2=vegetation, 3=cloud, 9=cirrus, 1=background
s2_ndvi = np.full((10, 10), 0.45, dtype=np.float32)
s2_scl = np.full((10, 10), 2, dtype=np.int16)
s2_scl[3, 3] = 3  # one cloudy pixel -> cloud_fraction = 0.01
s2 = np.stack([s2_ndvi, s2_scl])
np.save(os.path.join(OUT, "SYNTHETIC_sentinel2_sample.npy"), s2)

# Sentinel-1 SAR change anomaly (offline stub: near-zero change -> low stress)
# NDVI is primary per plan §7; SAR is the cloud fallback, so the stub carries no loss signal.
s1 = np.full((8, 8), 0.0, dtype=np.float32)
np.save(os.path.join(OUT, "SYNTHETIC_sentinel1_sample.npy"), s1)

# CHIRPS daily rainfall (mm)
chirps = np.full((4, 4), 5.0, dtype=np.float32)
np.save(os.path.join(OUT, "SYNTHETIC_chirps_sample.npy"), chirps)
# CHIRPS climatology baseline (wetter normal → deficit possible)
chirps_baseline = np.full((4, 4), 8.0, dtype=np.float32)
np.save(os.path.join(OUT, "SYNTHETIC_chirps_baseline_sample.npy"), chirps_baseline)

# ERA5-Land soil moisture (m3/m3, 0-5 cm)
era5 = np.full((3, 3), 0.28, dtype=np.float32)
np.save(os.path.join(OUT, "SYNTHETIC_era5_sample.npy"), era5)
# ERA5-Land soil moisture climatology baseline (wetter normal → drier anomaly possible)
era5_baseline = np.full((3, 3), 0.34, dtype=np.float32)
np.save(os.path.join(OUT, "SYNTHETIC_era5_baseline_sample.npy"), era5_baseline)

# NISAR L4 soil moisture (beta), m3/m3
nisar = np.full((2, 2), 0.26, dtype=np.float32)
np.save(os.path.join(OUT, "SYNTHETIC_nisar_sample.npy"), nisar)

# Sentinel-2 NDVI climatology baseline (constant normal/green NDVI)
s2_baseline = np.full((10, 10), 0.55, dtype=np.float32)
np.save(os.path.join(OUT, "SYNTHETIC_sentinel2_baseline_sample.npy"), s2_baseline)

for f in sorted(os.listdir(OUT)):
    print(f, os.path.getsize(os.path.join(OUT, f)))
