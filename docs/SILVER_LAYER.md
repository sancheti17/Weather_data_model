# Silver Layer: Standardized Hourly Grid Parquet

The Silver layer converts original ERA5 NetCDF and NOAA GFS GRIB2 Bronze files
into standardized, hourly, grid-level Parquet datasets for Maharashtra (MH),
Goa (GA) and Sikkim (SK). Implementation lives in
`src/india_weather/processing/`:

| Module | Responsibility |
|---|---|
| `transforms.py` | Pure unit/accumulation/QC transformations and `AccumulationSpec` classification |
| `readers.py` | ERA5 NetCDF (`xarray`/`netCDF4`) and GFS GRIB2 (`cfgrib`/`eccodes`) readers returning raw values plus native units and GRIB step attributes |
| `normalize.py` | Row-level standardization, metadata/provenance, raw-value retention and quality flags |
| `silver.py` | Bronze discovery, ERA5 chunk carry-over, atomic Parquet writer, idempotency and CLI |

---

## 1. Installation

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate
# Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt
```

Silver reads require `xarray`, `netCDF4`, `cfgrib`, `eccodes`, `pandas`,
`numpy`, and `pyarrow>=15` (for Parquet with `zstd` compression). No
credentials are required to *process* Bronze files; credentials are only used
by the ERA5 Bronze ingestor.

---

## 2. Run

After Bronze ingestion (`era5_ingestor.py` / `gfs_ingestor.py`), run:

```powershell
python -m india_weather.processing.silver --dry-run
python -m india_weather.processing.silver
python -m india_weather.processing.silver --source GFS --state MH,GA,SK
python -m india_weather.processing.silver --strict --json
```

To process genuinely cumulative ERA5 downloads instead of hourly totals:

```powershell
python -m india_weather.processing.silver --source ERA5 --accumulation-mode cumulative_diff
```

`strict=True` fails on Bronze files without a `.meta.json` sidecar or on any
normalization error; otherwise failing files are logged and reported in the
summary `errors` list. `load_settings()` provides `processing.silver` defaults
(`accumulation_mode`, `parquet_compression`, `strict`) which are overridden by
CLI flags and `WEATHER__PROCESSING__SILVER__*` environment variables.

### Output layout

Immutable, append-only Parquet files and normalization sidecars:

```text
data/processed/silver/
  source=ERA5/product=reanalysis/state_code=MH/version=era5_final/<bronze_stem>.parquet
  source=ERA5/product=reanalysis/state_code=MH/version=era5_final/<bronze_stem>.parquet.meta.json
  source=GFS/product=forecast/state_code=MH/version=gfs_oper/<bronze_stem>.parquet
  source=GFS/product=forecast/state_code=MH/version=gfs_oper/<bronze_stem>.parquet.meta.json
```

Non-default ERA5 accumulation modes add `__<accumulation_mode>` to the Parquet
stem so modes never overwrite each other. Re-running with the same Bronze
SHA-256, accumulation mode and row count skips the file (idempotent). Revised
ERA5T → final ERA5 or newer GFS runs are written to new version/run-scoped
paths; no Silver file is ever overwritten in place. Each sidecar records the
source Bronze path and SHA-256, row count, valid-time range, raw units, QC flag
counts and ingestion timestamp.

---

## 3. Target grain and schema (45 columns)

One row = one grid cell at one UTC valid hour for one source/product/run/version:
`(geo_type, geo_id, valid_time_utc, source, product, run_time_utc, version)`
where `geo_type="grid"` and `geo_id` is the `(latitude, longitude)` cell
coordinate.

| Group | Columns |
|---|---|
| Coordinates & time | `latitude`, `longitude`, `valid_time_utc`, `run_time_utc` (`NaT` for ERA5), `lead_hours` (`NaN` for ERA5) |
| Provenance | `source` (`ERA5`/`GFS`), `model`, `product` (`reanalysis`/`forecast`), `version` (`era5t`, `era5_final`, `gfs_oper`), `ingested_at_utc`, `state_code`, `bronze_path`, `bronze_sha256` |
| Accumulation metadata | `precip_accum_hours`, `radiation_accum_hours` |
| Canonical weather | `t2m_c`, `td2m_c`, `rh_pct`, `u10_ms`, `v10_ms`, `wind10m_ms`, `wind10m_dir_deg`, `u100_ms`, `v100_ms`, `wind100m_ms`, `gust_ms`, `precip_mm_hr`, `ghi_wm2`, `tcc_pct`, `msl_hpa` |
| Original source values | `raw_t2m`, `raw_td2m`, `raw_r2_direct`, `raw_u10`, `raw_v10`, `raw_u100`, `raw_v100`, `raw_gust`, `raw_precip`, `raw_radiation`, `raw_tcc`, `raw_msl` |
| Quality | `raw_units` (JSON per canonical raw key), `qc_flags` (`list[str]`), `qc_flag_count` |

`run_time_utc` (forecast initialization) is always kept separate from
`valid_time_utc`; `lead_hours = (valid_time_utc - run_time_utc) / 1h`.

---

## 4. Standard transformations

| Target | ERA5 source & native units | GFS source & native units | Transformation |
|---|---|---|---|
| `t2m_c`, `td2m_c` | `2m_temperature`, `2m_dewpoint_temperature` (K) | `TMP:2 m` (`2t`), `DPT:2 m` (`2d`) (K) | `K - 273.15` |
| `rh_pct` | derived from `t2m_c`, `td2m_c` | derived from `t2m_c`, `td2m_c` (GFS `2r` preserved as `raw_r2_direct`) | Magnus formula, clamped to `[0, 100]`, supersaturation flagged |
| `u10_ms`, `v10_ms`, `u100_ms`, `v100_ms` | 10 m / 100 m wind components (m/s) | `UGRD`/`VGRD` at 10 m / 100 m (m/s) | Direct pass-through after unit validation |
| `wind10m_ms`, `wind100m_ms` | derived from U/V | derived from U/V | `sqrt(u² + v²)` |
| `wind10m_dir_deg` | derived from 10 m U/V | derived from 10 m U/V | Meteorological from-direction `atan2(-u, -v)` mod 360 |
| `gust_ms` | `instantaneous_10m_wind_gust` (m/s) | `GUST` (m/s) | Direct pass-through |
| `precip_mm_hr` | `total_precipitation` (m) | `APCP` (`tp`, kg/m²) | See §5; final unit mm/hour |
| `ghi_wm2` | `surface_solar_radiation_downwards` (J/m²) | `DSWRF` (`sdswrf`, W/m²) | See §5; final unit average W/m² |
| `tcc_pct` | `total_cloud_cover` (0–1 fraction) | `TCDC` (`tcc`, %) | Fraction × 100 when `units == "(0 - 1)"`, else percent |
| `msl_hpa` | `mean_sea_level_pressure` (Pa) | `PRMSL` (`prmsl`, Pa) | `Pa / 100` |

All timestamps are normalized to UTC. GRIB `stepRange`/`stepType` and NetCDF
`units` attributes are read from the source files; nothing is guessed from
field names alone.

---

## 5. Accumulation semantics (critical)

**Never treat cumulative or period-accumulated forecast fields as hourly values
without first identifying and resolving their interval.**

### ERA5 hourly single levels

CDS ERA5 `total_precipitation` (m) and `surface_solar_radiation_downwards`
(J/m²) are **1-hour totals ending at `valid_time`**. Default
`accumulation_mode="hourly_totals"` therefore:

- precipitation: `raw × 1000` → `mm/hour` (no differencing);
- radiation: `raw / 3600` → average `W/m²` (no differencing);
- records `precip_accum_hours = radiation_accum_hours = 1.0`, adds
  `era5_1h_accum`, and flags the first hour of each downloaded chunk
  `first_hour_of_chunk` (CDS resets accumulations at chunk boundaries).

If a dataset is genuinely cumulative across the download, use
`--accumulation-mode cumulative_diff`: consecutive values are differenced and
divided by the actual elapsed hours, with carry-over of the last raw value (and
timestamp) from the preceding adjacent Bronze chunk so boundary hours are not
lost. Non-contiguous chunks discard stale carry-over.

### NOAA GFS 0.25

- `APCP` (`tp`, kg/m²) is a **period accumulation** described by GRIB
  `stepRange`: `0-1` for hourly f000–f120, `114-120` for 6-hourly f120–f240.
  The total is divided by the number of hours in the period (`12 kg/m²` over
  `114-120` → `2 mm/hour`) and `precip_accum_hours` is set to `1.0` or `6.0`
  (with `precip_period_6h` quality flag for 6-hour periods).
- Cumulative-since-run fields (`0-5 day`) are differenced between consecutive
  steps; without a preceding step the rate is `NaN` with
  `missing_accumulation_start`, never silently interpreted as an hourly total.
- `DSWRF` (`sdswrf`) is an **already-averaged W/m² flux** (`stepType="avg"`),
  passed through unchanged; `radiation_accum_hours` records the averaging
  period (`1.0` or `6.0`). GFS 0.25 does not provide cumulative J/m² SSRD or
  direct GHI/DNI/DHI.

Precision rule: quality flags are advisory; canonical fields carry the exact
value that follows from the recognized interval, and `NaN` when the interval or
starting value is unknown.

---

## 6. Missing, invalid and duplicate handling

- **Never interpolate or zero-fill missing values.** Absent GRIB messages,
  NetCDF NaN/fill values and infinities stay `NaN` and receive explicit flags
  (`missing_<field>`, `invalid_<field>`, `out_of_range_<field>`,
  `missing_<key>_field`, `invalid_raw_<key>`, `missing_raw_<key>`).
- Negative accumulation differences are invalidated with
  `negative_accumulation`; non-1-hour cumulative intervals receive
  `non_hourly_interval_<Nh>` and are divided by the true elapsed hours.
- Small dewpoint > temperature supersaturation (≤ 2 °C) is clamped to 100%
  with `clamped_rh_pct`; larger supersaturation yields `NaN` and
  `supersaturated_rh`. Missing temperature/dewpoint inputs yield `NaN` with
  `missing_rh_inputs`.
- ERA5T rows carry `preliminary`.
- When a GRIB2 file contains multiple fields mapping to one canonical raw key,
  `read_gfs` prefers instant over averaged `TCDC` and finite hour-based APCP
  periods over cumulative-since-run fields, recording the decision in
  `duplicate_notes`.
- Ambiguous ERA5 `expver`/`number` dimensions (>1 member) are rejected rather
  than silently selecting one.

### Quality flag reference

| Flag | Meaning |
|---|---|
| `first_hour_of_chunk` | First hour of an ERA5 download chunk; accumulation boundary |
| `era5_1h_accum` | ERA5 1-hour ending-at-valid_time accumulation |
| `preliminary` | ERA5T preliminary reanalysis (may be revised) |
| `precip_period_6h`, `radiation_period_6h` | GFS 6-hour accumulation/averaging period |
| `differenced_accumulation`, `missing_accumulation_start`, `negative_accumulation`, `non_hourly_interval_<Nh>`, `invalid_time_interval` | Cumulative differencing diagnostics |
| `missing_<field>`, `invalid_<field>`, `out_of_range_<field>` | Canonical field QC (e.g. `missing_t2m_c`, `out_of_range_t2m_c`) |
| `missing_<key>_field` | Source field absent from the Bronze file (e.g. `missing_precip_field`) |
| `invalid_raw_<key>`, `missing_raw_<key>` | Original source value invalid/NaN; original value retained in `raw_<key>` |
| `missing_rh_inputs`, `clamped_rh_pct`, `supersaturated_rh` | Magnus RH diagnostics |
| `radiation_interval_unverified` | Radiation accumulation interval could not be established |

---

## 7. Tests

```powershell
python -m pytest -q
```

`tests/test_transforms.py` covers every pure transformation (K→C, wind speed and
direction, Magnus RH, cloud cover fraction/percent, pressure, step-range
parsing, accumulation classification, hourly/period/cumulative precipitation,
J/m²→W/m² and GFS flux pass-through, QC bounds and flags).
`tests/test_silver.py` builds synthetic ERA5 NetCDF files and real
ecCodes-encoded GRIB2 fixtures to exercise both readers, normalization,
ERA5 chunk carry-over, Parquet round-trip and idempotent CLI/build behaviour
without network access.

Real NOAA GFS Bronze smoke outputs have been verified end-to-end (f000 missing
accum fields flagged, f001 1-hour period, f120 `114-120` 6-hour period), while
real ERA5 NetCDF download requires CDS credentials and is therefore tested via
NetCDF fixtures locally.
