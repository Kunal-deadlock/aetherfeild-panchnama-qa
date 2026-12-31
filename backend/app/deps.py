from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    # CDSE
    CDSE_CLIENT_ID: str = "cdse-public"
    CDSE_CLIENT_SECRET: str = ""
    CDSE_TOKEN_URL: str = "https://identity.dataspace.copernicus.eu/auth/realms/CDSE/protocol/openid-connect/token"
    CDSE_STAC_URL: str = "https://stac.dataspace.copernicus.eu/v1"
    # CDSE Sentinel Hub (Statistical API). Needs a Sentinel Hub OAuth client
    # created in the CDSE dashboard. Official docs (2026-12-26):
    # https://documentation.dataspace.copernicus.eu/APIs/SentinelHub/Overview/Authentication.html
    # https://documentation.dataspace.copernicus.eu/APIs/SentinelHub/Statistical/Examples.html
    SENTINELHUB_BASE_URL: str = "https://sh.dataspace.copernicus.eu"
    SENTINELHUB_CLIENT_ID: str = ""
    SENTINELHUB_CLIENT_SECRET: str = ""
    # Statistical API adapter is a config option, disabled by default. Turn on
    # (with S2_LIVE_ROUTE=statistical) only after the OAuth client exists.
    S2_STATS_ENABLED: bool = False

    # CHIRPS v3 (no key required). Verified layout from the official README and
    # directory listing (2026-12-25): https://data.chc.ucsb.edu/products/CHIRPS/v3.0/
    # Daily COG used by the live adapter:
    #   <base>/daily/final/rnl/cogs/YYYY/chirps-v3.0.rnl.YYYY.MM.DD.cog
    # (plain GeoTIFF without /cogs/ also exists: daily/final/rnl/YYYY/*.tif)
    CHIRPS_BASE_URL: str = "https://data.chc.ucsb.edu/products/CHIRPS/v3.0"

    # ERA5-Land (CDS API — account required; dataset Terms of Use must be
    # accepted manually on the dataset page). Verified from
    # https://cds.climate.copernicus.eu/how-to-api : url is .../api (v2 retired).
    ERA5_CDS_URL: str = "https://cds.climate.copernicus.eu/api"
    ERA5_CDS_KEY: str = ""

    # Copernicus Data Space Ecosystem (CDSE) — Sentinel-2 L2A (STAC + OData).
    # Credentials ONLY from .env; never commit or log them. Token flow verified
    # from https://documentation.dataspace.copernicus.eu/APIs/Token.html
    # (client_id=cdse-public, grant_type=password). Token lifetimes are
    # unverified (see Quotas page); we honour expires_in from the response.
    CDSE_USERNAME: str = ""
    CDSE_PASSWORD: str = ""

    # Adapter mode: "offline" (default) uses the SYNTHETIC / OFFLINE SAMPLE
    # stubs; "live" uses real adapters where available and falls back to the
    # offline stub if a live fetch fails.
    ADAPTER_MODE: str = "offline"

    # Caching and rate-limit handling (live adapters)
    CACHE_DIR: str = ".cache"
    CACHE_TTL_SECONDS: int = 86400
    STAC_CACHE_TTL_SECONDS: int = 3600
    HTTP_TIMEOUT_SECONDS: float = 30.0
    HTTP_MAX_RETRIES: int = 3
    HTTP_BACKOFF_SECONDS: float = 1.0
    HTTP_MIN_INTERVAL_SECONDS: float = 0.5
    # Live adapter limits (pilot defaults)
    S2_SEARCH_PAD_DAYS: int = 5
    # Sentinel-2 live route in ADAPTER_MODE=live:
    #   cog          Earth Search STAC + sentinel-cogs COG range reads (no account)
    #   odata        CDSE OData JP2 full download (CDSE username/password)
    #   statistical  CDSE Sentinel Hub Statistical API (needs OAuth client;
    #                also needs S2_STATS_ENABLED=true)
    S2_LIVE_ROUTE: str = "cog"
    # Earth Search (Element 84, AWS Open Data) STAC API for Sentinel-2 L2A COGs.
    # Official docs: https://github.com/Element84/earth-search
    S2_COG_STAC_URL: str = "https://earth-search.aws.element84.com/v1"
    S2_COG_COLLECTION: str = "sentinel-2-c1-l2a"

    # Sentinel-1 GRD live route (ADAPTER_MODE=live, pilot talukas only):
    # Microsoft Planetary Computer sentinel-1-grd COGs with an anonymous SAS
    # token (no account). Official docs (checked 2026-12-29):
    #   https://planetarycomputer.microsoft.com/docs/concepts/sas/
    #   https://planetarycomputer.microsoft.com/dataset/sentinel-1-grd
    # Calibration/noise formula: ESA S1 Product Spec S1-RS-MDA-52-7441 6.3.2/6.3.3.
    # Noise-floor reliability rule (ESA SentiWiki S1 Mission, Performance:
    # NESZ -22 dB or better). Sigma0 at or near the noise floor is UNRELIABLE,
    # never a loss signal. The floor at the plot pixel is the larger of the
    # documented NESZ and the calibrated noise LUT (noiseRangeLut *
    # noiseAzimuthLut / sigmaNoughtLut^2), plus a 3 dB guard band. The 3 dB
    # guard is a pilot default, not an ESA figure (noise power doubles in 3 dB).
    S1_PC_STAC_URL: str = "https://planetarycomputer.microsoft.com/api/stac/v1"
    S1_PC_COLLECTION: str = "sentinel-1-grd"
    S1_PC_SAS_URL: str = "https://planetarycomputer.microsoft.com/api/sas/v1/token/sentinel1euwest/s1-grd"
    # Latest GRD scene on or before the claim date, searched back this many days.
    S1_CLAIM_LOOKBACK_DAYS: int = 12
    S1_SPECKLE_WINDOW: int = 5
    S1_NESZ_DB: float = -22.0
    S1_NOISE_FLOOR_MARGIN_DB: float = 3.0

    # NISAR / Bhoonidhi
    NISAR_BHOONIDHI_URL: str = "https://bhoonidhi.nrsc.gov.in"
    NISAR_API_KEY: str = ""

    # Pilot-tuned defaults
    CLOUD_THRESHOLD: float = 0.40
    # NDVI validity: minimum fraction of clear plot pixels. Below this the NDVI
    # is INVALID (no anomaly, no CROP_NOT_DETECTED; SAR is context only).
    # 0.50 matches the baseline clear test (3x3 block, >=50% clear) so the
    # median NDVI always comes from at least half the plot pixels.
    NDVI_MIN_CLEAR_FRACTION: float = 0.50
    # Crop-presence threshold: plot NDVI must be strictly greater than this
    # to confirm a crop. PILOT DEFAULT (not calibrated); at or below it the
    # result is CROP_NOT_DETECTED (no stress evidence, NO_EVIDENCE queue).
    CROP_PRESENCE_MIN_NDVI: float = 0.3
    # Rainfall indicator window: claim season-to-date. A window shorter than
    # this gives no deficit (never a single day). 30 days covers at least six
    # CHIRPS pentads, so the normal is a stable seasonal accumulation.
    RAINFALL_MIN_WINDOW_DAYS: int = 30
    # Sentinel-2 claim scene lookback = maximum accepted scene age (days before
    # the claim date). No scene dated after the claim date is used. Stage 0:
    # 30-day age cap; the scene picker searches [claim_date - 30 d, claim_date].
    S2_CLAIM_LOOKBACK_DAYS: int = 30
    # Scene picker: "latest_clear" (Stage 0: newest scene with plot clear
    # fraction >= NDVI_MIN_CLEAR_FRACTION) or "least_cloudy" (old picker,
    # kept for comparison only).
    S2_SCENE_PICKER: str = "latest_clear"
    # Maximum candidate scenes read per plot, newest first (pilot cap).
    S2_MAX_CANDIDATE_SCENES: int = 8
    # Scene older than this is context only and never scored (pilot age cap).
    S2_SCENE_MAX_AGE_DAYS: int = 30
    # NDVI baseline is matched to the chosen scene's day-of-year window (+/- days).
    S2_BASELINE_DOY_HALF_WINDOW_DAYS: int = 15
    # Minimum retained years with at least one clear observation in that
    # window; below this the whole-season baseline is used (disclosed).
    S2_BASELINE_MIN_DOY_YEARS: int = 3
    PEER_FLAG_PERCENTILE: int = 20
    GAP_THRESHOLD: int = 20
    PEER_GROUP_MIN_SIZE: int = 10
    # CHIRPS climatology normal for the rainfall anomaly (the indicator that
    # uses CHIRPS). WMO 30-year normal period 1991-2020; every
    # year was verified available as pentad/daily COG on 2026-12-26. The
    # normal is built from CHIRPS v3 itself (range reads) so the anomaly never
    # compares absolute mm of different rainfall products.
    CHIRPS_NORMAL_START_YEAR: int = 1991
    CHIRPS_NORMAL_END_YEAR: int = 2020
    CHIRPS_NORMAL_MIN_YEARS: int = 20
    # Minimum-normal floor for the relative rainfall anomaly (mm, pilot
    # default). If the CHIRPS normal is positive but below this floor, the
    # anomaly denominator is the floor instead of the normal: anomaly =
    # (season - normal) / max(normal, floor). This stops tiny dry-season
    # normals from producing huge percentage anomalies. A normal of 0 or None
    # still gives no anomaly (anomaly None, stress 0, quality poor).
    CHIRPS_NORMAL_FLOOR_MM: float = 10.0
    # Parallel range reads for the CHIRPS normal block reads (capped at 4).
    CHIRPS_NORMAL_MAX_WORKERS: int = 4
    STRESS_BREAKPOINTS_JSON: str = '{"soybean":{"kharif":[0.1,0.3,0.5]},"cotton":{"kharif":[0.1,0.3,0.5]},"wheat":{"rabi":[0.1,0.3,0.5]},"gram":{"rabi":[0.1,0.3,0.5]}}'
    # Context-indicator stress breakpoints [mild, moderate, severe].
    # Rainfall anomaly is a FRACTION of the CHIRPS normal, so
    # [0.1, 0.3, 0.5] = 10%, 30%, 50% below normal. Soil moisture anomaly is
    # in m3/m3. Pilot-tuned defaults, not calibrated values.
    RAINFALL_BREAKPOINTS: list[float] = [0.1, 0.3, 0.5]
    SOIL_MOISTURE_BREAKPOINTS: list[float] = [0.05, 0.1, 0.15]

    # Server binding (localhost only)
    HOST: str = "127.0.0.1"
    PORT: int = 8000

    model_config = {
        "env_file": ".env",
        "env_file_encoding": "utf-8",
    }


settings = Settings()
