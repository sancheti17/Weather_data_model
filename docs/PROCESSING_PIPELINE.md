# Silver and Gold processing

## Run locally

Install the project requirements, provide a versioned district and state GeoJSON,
then run:

```bash
pip install -r requirements.txt
python -m india_weather.pipeline
```

To rebuild Silver and Gold from already downloaded Bronze files:

```bash
python -m india_weather.pipeline --skip-ingest
```

Use `--strict` to fail the acquisition run if a planned GFS resource is unavailable.
The pipeline writes a machine-readable summary to `data/processed/pipeline_report.json`.

## Layers

- **Bronze**: ERA5 NetCDF and GFS GRIB2, with provider request/run metadata, checksums,
  and sidecars. The ingestors remain responsible for retry and duplicate handling.
- **Silver**: `data/processed/silver/grid_weather.parquet`. One row per source, product,
  forecast run (where relevant), valid hour, and grid cell. Values are converted to
  canonical units. ERA5 accumulated precipitation (m) and surface solar radiation
  (J m-2) are differenced by grid cell after daily files have been concatenated.
  Accumulation resets are flagged.
- **Gold**: district and state Parquet/CSV files, plus latest-as-of forecast and best
  available reanalysis selection tables. Wind components are spatially averaged before
  speed and direction are derived.

## Spatial method

Grid cells are constructed from adjacent coordinate midpoints and projected with
the configured equal-area CRS before polygon intersection. Intersection area is
normalized within each district/state. A region with no intersecting cell uses the
nearest grid-cell centroid and receives a `nearest_fallback` QC flag. The weight
artifacts retain their grid coordinate vectors and geometry identifiers.

The point helper `interpolate_point_weather` provides bilinear interpolation on
the four surrounding grid nodes (with edge clamping when a point lies outside
the grid extent). The CLI can persist a point extract after the pipeline run:

```bash
india-weather --skip-ingest --point-lat 19.0760 --point-lon 72.8777
```

It writes a point-specific Parquet file under `data/processed/gold/`.

## Selection and revisions

`select_forecast_latest_as_of` excludes runs initialized after the requested
as-of timestamp and, when ingestion timestamps are present, excludes data not yet
ingested by that time. It then selects the newest eligible initialization per
geography and valid hour. This allows late-arriving older runs to be retained in
Silver without displacing newer runs in an as-of view.

`select_reanalysis_best` prefers final ERA5 over ERA5T while retaining both
versions in Silver/Gold source-grain tables. A later final file therefore changes
the best-available view without destroying the preliminary record.

## Important data limitations

- The pipeline requires user-supplied district and state boundary files. Confirm
  the source, licence, LGD identifiers, publication date and boundary vintage;
  do not assume every GeoJSON property schema is identical.
- ERA5 accumulation differencing requires consecutive hours per grid cell. The
  first available hour has no previous value and remains null rather than being
  fabricated. Missing hours should be investigated before using daily sums.
- GFS precipitation and radiation are decoded from the selected GRIB statistical
  messages. Validate the provider's `stepRange`/statistical interval semantics
  against the exact downloaded cycle before treating them as hourly increments
  or means. Silver converts GFS APCP period accumulations from kg m-2 (= mm) to an
  average mm/hour using the GRIB `stepRange` duration. It fails closed when
  that duration is absent. GFS DSWRF remains the provider's averaged W m-2
  flux and is never divided by 3600.
- Forecast and reanalysis values are model products, not station observations.
  The 0.25-degree grid smooths coastal gradients and complex Himalayan terrain.
- A complete multi-run backfill can be large. Use the configured run/lead plan
  and monitor disk space; do not interpret missing provider files as zero weather.

## Correction and rerun demonstration

1. Run acquisition twice. Verified Bronze artifacts should be reused by the
   ingestors; output tables are rebuilt atomically from Bronze on each run.
2. To simulate a reanalysis correction, place a valid later ERA5 Bronze file
   and sidecar for the same time/grid in the Bronze tree. Silver keeps both
   versions and `reanalysis_best.parquet` selects `era5_final`.
3. To simulate a late forecast, add an older-run GRIB2 artifact after a newer
   run exists. Both are retained; an as-of selection uses the newest run that
   was initialized and ingested by the chosen cutoff.

These are processing-layer behaviors. A full live correction/late-file
demonstration still requires real provider artifacts and matching sidecars.


## Assignment deliverables added

Prepare boundaries (ADM1/ADM2) and record source/licence/version/checksums:

```bash
python scripts/download_boundaries.py
```

Run deterministic correction and late-arrival scenarios (the generated values
are explicitly synthetic fixtures, not weather data):

```bash
python scripts/run_scenarios.py
```

After a successful real-data pipeline run, generate assignment analytics:

```bash
python scripts/build_analytics.py
```

See [ASSIGNMENT_COMPLETION.md](ASSIGNMENT_COMPLETION.md) for a clean-checkout
walkthrough, expected outputs, provider credentials and the remaining live-data
requirements. The project does not commit live ERA5/GFS payloads: ERA5 requires
the operator's CDS credentials, and raw weather files are large. Preserve
representative provider samples with their original sidecars and manifests in a
versioned release artifact when available.
