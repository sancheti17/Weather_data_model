# ERA5 Historical Weather Ingestion (Copernicus CDS)

This guide covers installation, credentials, sample configuration, execution,
validation, and ERA5/ERA5T revision behaviour for
`src/india_weather/ingestion/era5_ingestor.py`.

## 1. Installation

Python 3.10+ is required. From the repository root:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1       # Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt
```

For ERA5 specifically, the minimum packages are `cdsapi>=0.7.2`, `PyYAML`,
`xarray`, and `netCDF4` (all included in `requirements.txt`).

## 2. CDS credentials (never commit or hardcode)

1. Create a free account at <https://cds.climate.copernicus.eu/>.
2. Accept the licence for the
   [ERA5 hourly single levels](https://cds.climate.copernicus.eu/datasets/reanalysis-era5-single-levels)
   dataset.
3. Get your API URL and personal access token from your CDS profile
   ("API token" / "How to use the API") and configure **one** of:

   **Option A — `~/.cdsapirc`** (recommended, used by `cdsapi` automatically):

   ```text
   url: https://cds.climate.copernicus.eu/api
   key: <UID>:<API_KEY>
   ```

   **Option B — `.env` in the repository root** (copy `.env.example` first):

   ```dotenv
   CDSAPI_URL=https://cds.climate.copernicus.eu/api
   CDSAPI_KEY=<UID>:<API_KEY>
   ```

   `india_weather.config.load_settings()` loads `.env` into the process
   environment; `ERA5Ingestor` passes `CDSAPI_URL`/`CDSAPI_KEY` (or
   `CDS_API_URL`/`CDS_API_KEY`) to `cdsapi.Client()`. Placeholder values such as
   `YOUR_UID:YOUR_API_KEY` are ignored so a real `~/.cdsapirc` still works.

`.env`, `~/.cdsapirc`, `data/`, and `logs/` are excluded by `.gitignore`.

## 3. Sample configuration

`config/settings.yaml` is the single source of truth; the relevant ERA5 block:

```yaml
scope:
  states:
    - { name: "Maharashtra", code: "MH", lgd_state_code: "27",
        bbox: { north: 22.10, west: 72.60, south: 15.60, east: 80.90 } }
    - { name: "Goa", code: "GA", lgd_state_code: "30",
        bbox: { north: 15.85, west: 73.60, south: 14.75, east: 74.50 } }
    - { name: "Sikkim", code: "SK", lgd_state_code: "11",
        bbox: { north: 28.15, west: 88.00, south: 27.00, east: 88.95 } }
  time_window:
    start_date: "2026-04-01"
    end_date: "2026-04-07"
    start_utc: "2026-04-01T00:00:00Z"
    end_utc: "2026-04-07T23:00:00Z"   # 168 hourly slots

sources:
  era5:
    enabled: true
    provider: "copernicus_cds"
    dataset: "reanalysis-era5-single-levels"   # current official CDS identifier
    product_type: "reanalysis"
    format: "netcdf"
    data_format: "netcdf"       # current CDS request key
    download_format: "unarchived"
    grid_resolution_deg: 0.25
    grid: [0.25, 0.25]
    area_order: ["north", "west", "south", "east"]
    ingestion:
      chunk_by_day: true        # one request per state x day (21 requests for 7 days)
      max_retries: 4
      backoff_seconds: 5
      backoff_multiplier: 2.0
      max_backoff_seconds: 60
      validate_netcdf_variables: true
      final_lag_days: 90
      preliminary_lag_days: 5
      max_window_days: 7
    variables:
      - "2m_temperature"
      - "2m_dewpoint_temperature"
      - "10m_u_component_of_wind"
      - "10m_v_component_of_wind"
      - "100m_u_component_of_wind"
      - "100m_v_component_of_wind"
      - "total_precipitation"
      - "total_cloud_cover"
      - "surface_solar_radiation_downwards"
      # extra optional CDS fields already enabled in settings.yaml:
      - "instantaneous_10m_wind_gust"
      - "mean_sea_level_pressure"
    revision_policy:
      accept_preliminary: true
      preliminary_label: "era5t"
      final_label: "era5_final"
      prefer: "era5_final"

storage:
  raw_dir: "data/raw"
```

The nine required variables are validated before any request; if any are
missing from configuration or from the downloaded NetCDF, ingestion raises
`IngestionError` — **no values are fabricated or filled in**.

Override the window/directories without editing YAML via environment variables:

```powershell
$env:WEATHER_START_DATE = "2026-03-01"
$env:WEATHER_END_DATE   = "2026-03-07"
$env:WEATHER_RAW_DIR    = "data/raw"
```

## 4. Run ingestion

```powershell
python -m india_weather.ingestion.era5_ingestor
```

Or programmatically:

```python
from india_weather.config import load_settings
from india_weather.ingestion.era5_ingestor import ERA5Ingestor

settings = load_settings()
ingestor = ERA5Ingestor(settings.era5, settings.raw_dir, settings=settings)
result = ingestor.ingest_all()
print(result["downloaded"], "new files;", result["skipped"], "reused")
```

### Bronze-layer layout

Original downloaded NetCDF files are stored immutably:

```text
data/raw/era5/single_levels/
  date=2026-04-01/bbox=MH/version=era5_final/request=<fingerprint>.nc
  date=2026-04-01/bbox=MH/version=era5_final/request=<fingerprint>.meta.json
  date=2026-04-01/bbox=MH/version=era5t/request=<fingerprint>.nc      # earlier preliminary revision
  date=2026-04-01/bbox=MH/version=era5t/request=<fingerprint>.meta.json
  ...
  era5_manifest.json
```

Each `.meta.json` sidecar records: CDS dataset, product type, full request
parameters, deterministic request fingerprint, state bbox, UTC window and hour
count, `acquisition_time_utc` / `retrieved_at_utc`, CDS `request_id`,
`cdsapi` client version, `version` + `version_source`, variable list, file name,
size, and SHA-256 checksum. No credentials are written to disk.

### Reliability features

- **Idempotency:** the filename is derived from a SHA-256 fingerprint of the
  request + state + window. Rerunning skips verified files rather than creating
  duplicates.
- **Atomic writes:** downloads go to `<file>.part` and are promoted only after
  validation.
- **Incomplete/corrupt files:** bad `.nc` or `.part` files are archived as
  `*.incomplete-<UTC timestamp>` (original bytes preserved) and re-fetched.
- **Retries:** exponential backoff with jitter on network/queue/429/5xx errors;
  non-retryable 4xx (e.g. 401, invalid request) fails immediately.
- **Current & legacy CDS request keys:** sends `data_format` + `download_format`
  (current CDS); falls back once to legacy `format` on a 400 parameter error.
- **Strict validation:** checks NetCDF magic bytes, SHA-256 against the sidecar,
  zero-length files, time dimension, and all required variables via xarray.

## 5. Validation script

```powershell
python scripts/validate_era5.py                 # offline check, human-readable
python scripts/validate_era5.py --strict --json # fail if any expected file is missing
python scripts/validate_era5.py --state MH --state GA
```

It computes the exact expected Bronze paths from `settings.yaml`, verifies each
NetCDF file and sidecar, and reports missing, invalid, and version-tagged files.
It never contacts CDS and never prints credentials.

## 6. ERA5 vs ERA5T revision behaviour

| Aspect | ERA5T (preliminary) | ERA5 (final) |
|---|---|---|
| Latency | ~5 days after real time | ~2–3 months after real time |
| Stability | Values may be revised | Frozen, publication-quality |
| CDS access | Served automatically by `reanalysis-era5-single-levels` for recent dates | Same dataset; CDS switches to final data once available |
| Request flag | None — cannot force final ERA5 for recent dates | None needed |

Consequences for this platform:

1. A request for a recent 7-day window (e.g. within the last 5 days) returns
   **ERA5T** even though `product_type: "reanalysis"` was requested.
2. ERA5T values can change later. Do **not** overwrite the original Bronze
   file when the final version is published.
3. `ERA5Ingestor` tags each file `era5t` or `era5_final` (from NetCDF global
   attributes when present, otherwise a documented date-age heuristic stored as
   `version_source`) and stores it under a version-scoped path with a versioned
   request fingerprint. Re-requesting the same window after final ERA5 is
   released produces a new immutable file; the original ERA5T file stays
   untouched and both versions coexist in the Bronze layer.
4. Downstream selection (see `processing.reanalysis_selection.prefer:
   "era5_final"`) picks final ERA5 when available and falls back to ERA5T,
   preserving revision history. The canonical row grain includes `version`, so
   both versions remain queryable.

## 7. Troubleshooting

- **`CDS credentials not found`** — configure `~/.cdsapirc` or `.env` as above.
- **`You must accept the terms of the dataset`** — accept the ERA5 licence on
  the CDS website, then retry.
- **`HTTP 401 Unauthorized`** — check `<UID>:<API_KEY>` format and that the CDS
  API token is active.
- **`Missing required ERA5 variables`** — CDS returned an incomplete or
  non-ERA5 file; the bad file is archived as `.incomplete-*` for inspection and
  ingestion fails loudly.
- **Queue/rate/timeouts** — increase `ingestion.max_retries` /
  `backoff_seconds`, or keep `chunk_by_day: true` to reduce request size.
