# Weather Data Product for Indian Districts & States (Power Demand/Supply Context)

## 1) Scope
- **States (3):** Maharashtra, Goa, Sikkim (covers a large western state with heat/solar load, a small coastal state, and a Himalayan/state with complex terrain — good coverage/diversity for the design).
- **Window:** any contiguous **7-day** period (example: `2026-04-01T00:00:00Z` to `2026-04-07T23:00:00Z`, 168 hourly slots). Design is window-agnostic.
- **Geographies:** every district in the 3 states, each state aggregate, and arbitrary point queries.
- **Products:** (a) hourly gridded **reanalysis** (what happened) and (b) hourly gridded **forecasts** (what was forecast at the time).

## 2) Public sources (selected)

| Role | Source | Why selected | Access | Grain / cadence |
|---|---|---|---|---|
| Reanalysis (past) | **ERA5 hourly single levels** (ECMWF / Copernicus CDS) | Widely used "gold standard" global reanalysis; hourly; consistent long record; variables map directly to power (temp, radiation, wind); free/public | CDS API (`cdsapi`), NetCDF/GRIB | 0.25° (~31 km), hourly, global; ~5-day latency; preliminary **ERA5T** later replaced by final ERA5 |
| Forecast | **NOAA GFS v16** (NCEP) | Free, reliable, global; **4 runs/day** captures "forecast at the time"; hourly steps; easy bulk access | NOMADS GRIB filter or AWS Open Data `noaa-gfs-bdp-pds` | 0.25°, runs 00/06/12/18 UTC, hourly f000-f120 (3-hourly beyond), to 16 days |
| Geography | **DataMeet India district boundaries** (LGD-aligned) / LGD | Public, canonical district/state polygons for spatial aggregation | GeoJSON/Shapefile (versioned) | static, versioned on boundary changes |
| Validation (optional) | **IMD gridded/station observations**, MOSDAC | India-specific ground truth / bias checks | IMD/MOSDAC portals | varies (often daily/coarser public access) |

**Why these over alternatives (primary):** IMD hourly gridded reanalysis is not as openly machine-accessible at national hourly scale; MERRA-2 is coarser (0.5°x0.625°) and weaker for district detail; ECMWF open-data IFS is a strong secondary forecast (open since 2022) but GFS is simpler to bulk-fetch at 0.25° with full run history. ERA5+GFS form a reproducible, fully public baseline.

## 3) Limitations
- **Spatial smoothing:** 0.25° (~25-31 km) misses urban heat islands, sharp coastal gradients, and terrain effects; small districts may contain few/no cell centers.
- **Reanalysis != observations:** ERA5 is model-based; known biases (humidity/extremes/coastal wind). Production should bias-correct against stations.
- **Forecast skill vs lead:** temperature skill is decent at 1-2 day lead; cloud, wind gusts, and precipitation degrade faster and carry systematic regional/seasonal bias.
- **Latency & revision:** ERA5T is preliminary (~5-day latency) and may be replaced by final ERA5 ~2-3 months later (values can change).
- **Variable semantics:** units and accumulation conventions differ (K vs °C, J/m² accumulations vs W/m², instantaneous vs averaged). Mis-handling doubles/halves values.
- **Boundary drift:** district splits/renames (LGD updates) break naive joins; boundaries must be versioned.
- **Edge cases:** coastal/sea cells, leap hours, missing GRIB messages, partial run publication.

## 4) Target (canonical) data model
**Grain:** one row per `(geo_type, geo_id, valid_time_utc, source, product, run_time_utc, version)`.

```text
geo_type            'point' | 'district' | 'state'
geo_id              string  (LGD district code / state code / point id)
geo_name            string
valid_time_utc      timestamptz (hourly, top-of-hour, UTC)
source              'ERA5' | 'GFS'
product             'reanalysis' | 'forecast'
run_time_utc        timestamptz NULL for reanalysis; forecast issue/cycle time
lead_hours          int NULL for reanalysis (= valid_time - run_time)
version             'era5t' | 'era5_final' | 'gfs_oper'
ingested_at_utc     timestamptz
# normalized fields (power-relevant)
t2m_c               2m air temperature (°C)                     -> cooling/heating demand
td2m_c              2m dew point (°C)
rh_pct              relative humidity (%)  (derived, Magnus)    -> apparent heat
t_apparent_c        apparent temperature / heat index (°C)      -> cooling demand proxy
precip_mm           precipitation (mm/hr)
wind10m_ms          10m wind speed (m/s)                        -> wind generation
wind10m_dir_deg     10m wind direction (deg, meteorological)
wind100m_ms         100m wind speed (m/s) where available        -> hub-height proxy
gust_ms             wind gust (m/s) where available
ssrd_wm2            surface shortwave radiation down (W/m², hourly mean) -> solar generation
tcc_frac            total cloud cover (0-1)                     -> solar attenuation
msl_hpa             mean sea level pressure (hPa)
# quality / provenance
qc_flags            text[] (missing, clamped, preliminary, nearest_fallback)
source_cell_count   int
agg_method          'area_weighted' | 'nearest' | 'bilinear'
```

**Principles:** store immutable source-grain facts; compute "best/current" views on top (never overwrite history). Store UTC; expose IST (UTC+05:30) for power operations.

## 5) Field mapping (source -> target)

| Target | ERA5 field (CDS) | GFS field (GRIB) | Transform / note |
|---|---|---|---|
| t2m_c | `2m_temperature` (K) | `TMP` 2 m above ground (K) | K - 273.15; instantaneous |
| td2m_c | `2m_dewpoint_temperature` (K) | `DPT` 2 m (K) | K - 273.15 |
| rh_pct | (derive from t2m, td2m) | `RH` 2 m (%) or derive | use Magnus formula consistently across sources |
| precip_mm | `total_precipitation` (m, accumulated) | `APCP` surface (kg/m^2=mm, accumulated) | hourly = value(t) - value(t-1); handle step/reset |
| wind10m_ms | `10m_u_component_of_wind`, `10m_v_component_of_wind` (m/s) | `UGRD`/`VGRD` 10 m (m/s) | `sqrt(u^2+v^2)`; aggregate components, then recompute |
| wind10m_dir_deg | u10,v10 | UGRD,VGRD | `(270 - atan2(v,u)*180/pi) mod 360` (met convention) |
| wind100m_ms | `100m_u/v_component_of_wind` | `UGRD`/`VGRD` 100 m (when present) | same as 10m; optional but valuable for wind power |
| gust_ms | `instantaneous_10m_wind_gust` (m/s) | `GUST` surface (m/s) | instantaneous max in period |
| ssrd_wm2 | `surface_solar_radiation_downwards` (J/m^2, accumulated) | `DSWRF` surface (W/m^2, avg/accum per GFS table) | ERA5: diff/3600 -> W/m^2 hourly mean; confirm GFS accumulation window |
| tcc_frac | `total_cloud_cover` (0-1) | `TCDC` entire atmosphere (%) | GFS / 100 |
| msl_hpa | `mean_sea_level_pressure` (Pa) | `PRMSL` mean sea level (Pa) | Pa / 100 |

Notes: keep native accum/instant semantics in raw; normalize in transform. Compute `t_apparent_c` (heat index / Steadman) from t2m+rh for demand modeling.

## 6) Acquisition (reliable, idempotent)
### ERA5 (CDS)
1. Request per day x bbox (state bounding boxes, padded) to limit size/queue time; variables as above; NetCDF.
2. Auth via `~/.cdsapirc`; respect CDS queue/rate limits; exponential backoff + jitter; resume-safe.
3. Raw (immutable): `raw/era5/single_levels/date=YYYY-MM-DD/bbox=<name>/request=<id>.nc` + sidecar JSON (request params, checksum, retrieved_at, CDS response).
4. Idempotent: skip if checksum matches; re-fetch only on corruption/missing.

### GFS (NOMADS / AWS)
1. For each run (00/06/12/18 UTC) fetch hourly steps covering the 7-day valid window (e.g. f000..f168 as needed). Use GRIB filter (vars+levels) or AWS S3 object copy to cut volume.
2. Raw: `raw/gfs/run=YYYYMMDDHH/step=f###.grib2` (immutable) + manifest (expected vs present, checksums).
3. Poll per cycle; handle late publication (retry window); record `run_time_utc` = cycle. Idempotent: object-exists + size/checksum gate.

### Geography
- Store district/state GeoJSON with `lgd_id`, `name`, `state_lgd_id`, `valid_from/to`, `geometry` (EPSG:4326), `area_km2`. Version on LGD updates.

## 7) Gridded -> district & state (method)
1. **Load grid** per valid hour (xarray + cfgrib/eccodes). Normalize coords, units, timestamps to UTC.
2. **Precompute weights per geometry (versioned, deterministic):**
   - Project to an equal-area CRS for India (e.g. EPSG:7755 or India Lambert Azimuthal Equal Area) for correct area.
   - Build grid-cell polygons; intersect with district polygons.
   - `w_i = area(intersection(cell_i, district)) / area(district)`, normalized to sum 1.
   - Tiny/no-overlap districts: fallback to nearest cell center (`agg_method=nearest`, flagged).
   - State weights: aggregate over the district union (equivalent to area rollup of district values when districts partition the state). Store `source_cell_count`.
3. **Aggregate per hour:**
   - Scalars (t2m, rh, ssrd, tcc, msl, precip): area-weighted mean, `sum(w_i * x_i) / sum(w_i)`.
   - Wind: aggregate `u`,`v` components with weights, then recompute speed/dir (never average directions/speeds directly).
   - Precip/solar accumulations: convert to hourly rates *before* spatial aggregation.
4. **Point query:** bilinear interpolation on the native grid (xarray interp) for arbitrary lat/lon; return `agg_method=bilinear`.
5. **Persist:** hourly rows for every district and state; keep weights artifact (`weights/<geo_version>/<grid>.parquet`) so runs are cheap and reproducible.

## 8) Overlapping / revised information (core reliability)
### Forecast overlaps (multiple runs cover same valid hour)
- Store **all** runs (append-only). Unique key: `(geo_type, geo_id, valid_time_utc, source, run_time_utc)`.
- `lead_hours = valid_time_utc - run_time_utc` stored explicitly.
- Views (deterministic):
  - **`forecast_latest_as_of(as_of_time)`**: per valid hour pick max `run_time_utc` where `run_time_utc <= as_of_time`. This answers "what was forecast at the time" (backtest-safe).
  - **`forecast_by_lead(lead_bucket)`**: e.g. day-ahead = lead 24-47h, for skill evaluation.
  - **`forecast_current`**: latest run available now.
- Never discard older runs; they are the audit trail of "what was known when".

### Reanalysis revisions (ERA5T -> ERA5 final)
- Ingest ERA5T when available; write rows with `version='era5t'`, `ingested_at_utc`.
- When final ERA5 is published for the same valid times, ingest as **new rows** with `version='era5_final'` (do not mutate in place).
- **`reanalysis_best` view** precedence per `(geo_type, geo_id, valid_time_utc, source)`: `era5_final` > `era5t` (then latest `ingested_at_utc`).
- Full key includes `version`, so both coexist for audit/repro.

### General rule
Append-only raw + versioned canonical + deterministic "best/latest" materialized views = reproducible, debuggable, and safe against late/revised data.

## 9) Quality & reliability controls
- **Schema/range:** temp [-60,60]°C, rh [0,100], wind/ssrd >= 0, tcc [0,1], dir [0,360).
- **Completeness:** expect 24 rows/day/geo(/run); detect gaps; re-fetch missing raw; mark `missing`.
- **Spatial consistency:** state == area-weighted rollup of its districts (tolerance for floating point).
- **Cross-source check (optional):** ERA5 vs GFS f000/analysis for overlapping hours.
- **Idempotency:** content checksums; atomic publish (write temp then swap/transaction).
- **Observability:** per-run manifest (expected/present/missing), ingest timestamps, row counts.

## 10) Minimal pipeline layout
```text
ingest/
  fetch_era5.py        # CDS requests -> raw NetCDF (immutable)
  fetch_gfs.py         # run/step GRIB download (immutable)
geo/
  build_weights.py     # district/state grid weights (versioned artifact)
transform/
  normalize.py         # GRIB/NC -> canonical hourly grid (units/time/accum)
  aggregate.py         # grid -> district/state hourly (area-weighted)
serve/
  views.sql|py         # reanalysis_best, forecast_latest_as_of, by_lead
  query.py             # point/district/state access
store/
  raw/                 # immutable source files + manifests
  canonical/           # partitioned parquet (or Postgres/Timescale)
  marts/               # materialized best/latest views
```
Suggested stack: Python, `xarray`/`cfgrib`/`ecCodes`, `geopandas`/`shapely` (pyproj), `duckdb`/Parquet (or Postgres+Timescale), scheduled (cron/Airflow/GitHub Actions). All sources public and scriptable.

## 11) What "done" looks like for the 7-day deliverable
- 3 states x (all districts + 1 state row) x 168 hours x {reanalysis_best} populated.
- Forecast table containing all 00/06/12/18 runs whose valid times intersect the window, with `forecast_latest_as_of` resolving per hour.
- Weight artifact + manifest committed; query demo: point(lat,lon), district, state, and "forecast as of <time>".
