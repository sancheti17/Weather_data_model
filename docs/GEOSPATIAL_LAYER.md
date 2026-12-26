# Geospatial Layer: Grid → District/State Gold Datasets

Converts hourly Silver grid data (`data/processed/silver/**/*.parquet`) into
district- and state-level hourly weather for Maharashtra (MH), Goa (GA) and
Sikkim (SK). Implementation: `src/india_weather/geospatial/`.

| Module | Responsibility |
|---|---|
| `boundaries.py` | Load GeoJSON/GeoPackage district & state boundaries; canonical LGD ids/names/state codes; invalid-geometry repair |
| `weights.py` | Grid-cell polygons from Silver centres; cell×boundary intersections in EPSG:7755; area weights; nearest fallback |
| `aggregate.py` | Area-weighted hourly aggregation (vector-mean wind), coverage validation |
| `pipeline.py` | CLI + atomic outputs: `district_weather.parquet`, `state_weather.parquet`, `spatial_weights.parquet`, `spatial_manifest.json` |

`processing/aggregate.py` delegates here (legacy signatures preserved);
`processing/selection.py` implements `forecast_latest_as_of` and
`reanalysis_best` views over the Gold rows.

---

## 1. Run

Place boundary files first (public DataMeet/LGD-aligned GeoJSON or
GeoPackage; configure `geography.boundary_file` / `state_boundary_file` and
`geography.boundary_version` in `config/settings.yaml`):

```powershell
python -m india_weather.geospatial.pipeline --dry-run
python -m india_weather.geospatial.pipeline --state MH,GA,SK
python -m india_weather.geospatial.pipeline --strict --json
```

Example with explicit paths:

```powershell
python -m india_weather.geospatial.pipeline `
  --district-boundaries data/external/india_districts.geojson `
  --state-boundaries data/external/india_states.geojson `
  --boundary-version datameet_2024_lgd `
  --silver-dir data/processed/silver --out-dir data/processed/gold
```

If no state-boundary file exists, states are dissolved (union) from their
districts, guaranteeing districts partition the state. Outputs are written
atomically (temp file + rename) to `data/processed/gold/`.

Required boundary fields (aliases accepted): district id
(`district_lgd_code`/`lgd_id`/`district_id`), district name
(`district_name`/`name`), state LGD id (`state_lgd_code`), state name/code.
District names, district IDs (LGD) and state IDs are preserved verbatim on
every output and weight row. State code (`MH`/`GA`/`SK`) is derived from the
state LGD id (27/30/11) or name when the file has no code column.

## 2. Methodology

1. **Cells:** Silver unique `(latitude, longitude)` centres per
   `(source, model, state_code)` grid become cell polygons with edges midway
   between centres (half-spacing at domain edges).
2. **Projection:** boundaries and cells are projected to **EPSG:7755**
   (India Lambert Azimuthal Equal Area) for all area calculations — never
   degrees. `intersection_area_km2`, `geo_area_km2`, `cell_area_km2` are in km².
3. **Weights:** `weight_fraction_of_geo = intersection_km² / geo_km²`
   (sums to `coverage_fraction` ≤ 1); `weight_normalized` renormalizes
   intersecting cells to sum to 1 per geography.
4. **Aggregation (per hour, never a plain arithmetic mean):**
   scalars `Σ(w·x)/Σ(w_valid)` with weights renormalized over finite cells;
   wind U/V are weighted-meaned first, then speed/direction are recomputed
   (`transforms.compute_wind_speed/direction`). Gust is area-weighted like
   other scalars (it is a within-period max per cell, not a direction).
5. **State level** uses direct cell→state weights (equivalent to the
   district-area rollup when districts partition the state); a
   `processing.aggregate.aggregate_to_states(district_rows=...)` rollup is
   also available.

### Edge cases

- **Coastal districts:** intersections are clipped to the district (land)
  polygon, so offshore portions of coastal cells contribute nothing.
- **Small districts / no intersection:** documented fallback = nearest cell
  centre to the district representative point (`agg_method='nearest'`,
  `is_fallback=True`, `nearest_distance_km`, QC flag `nearest_fallback`),
  refused beyond `nearest_fallback_max_distance_km` (default 50 km) or when
  `nearest_fallback: false` — then the district stays missing and coverage
  validation reports it. Values are never fabricated or interpolated.
- **Low coverage:** `coverage_fraction < low_coverage_threshold` (0.5) adds
  `low_spatial_coverage`; districts smaller than one cell are marked
  `smaller_than_cell` in the weights.
- **Mountainous regions (Sikkim):** area weights are geometrically correct,
  but 0.25° cells smooth sub-grid elevation effects. Silver carries no
  elevation/DEM, so no lapse-rate correction is applied; under-resolved
  districts surface via `smaller_than_cell` / `low_spatial_coverage` flags
  instead of a silent correction.

### Provenance on every row

`agg_method`, `agg_methodology`, `boundary_version`, `area_crs`,
`coverage_fraction`, `source_cell_count`, `valid_cell_count`, `qc_flags`
(Silver flags inherited + spatial flags), plus the full Silver grain
`(geo_type, geo_id, valid_time_utc, source, product, run_time_utc, version)`.
`spatial_manifest.json` records methodology, boundary version, CRS, row
counts and per-geography validation results.

## 3. Outputs

| File | Grain | Key columns |
|---|---|---|
| `district_weather.parquet` | district × hour × source/product/run/version | `geo_id`, `geo_name`, `state_id`, `state_code`, weather fields, `coverage_fraction`, `agg_method`, `qc_flags` |
| `state_weather.parquet` | state × hour × … | same, `geo_type='state'` |
| `spatial_weights.parquet` | geography × grid cell (per source/model/state grid) | `geo_level`, `intersection_area_km2`, `weight_fraction_of_geo`, `weight_normalized`, `coverage_fraction`, `is_fallback`, `nearest_distance_km` |

## 4. Validation

`validate_coverage()` checks every expected district/state is present with
all expected hours, reporting `missing_geography`, `missing_hours`,
`low_spatial_coverage`, `nearest_fallback` with per-group
expected/observed/missing counts. The pipeline runs it for both levels;
`--strict` exits non-zero / raises on any error-status geography.

## 5. Tests

```powershell
python -m pytest -q tests/test_geospatial.py
```

Synthetic GeoJSON boundaries + in-memory Silver frames cover: ID/name/state
preservation, dissolved states, midpoint cell edges, exact area weights,
offshore clipping, nearest fallback (on/off), weighted-vs-arithmetic means,
NaN-not-zero, vector-mean wind (speed 1.67 vs naive 5.0), state rollup,
missing-district validation, strict pipeline failure, all three Parquet
outputs, and the forecast/reanalysis selection views.
