# Assignment completion and reproducibility guide

## Prepare administrative boundaries

Install the package and run:

```bash
pip install -e .
python scripts/download_boundaries.py
```

The script queries geoBoundaries gbOpen for India ADM1 and ADM2, filters the
configured states, associates districts to states by representative-point
containment, and writes the GeoJSON files configured in `settings.yaml`.
It also writes `data/external/boundaries_manifest.json` with provider IDs,
represented boundary year, source, licence, download URLs, acquisition time,
feature counts and SHA-256 checksums.

Licence: CC BY 4.0 (gbOpen). Attribution: geoBoundaries / William & Mary
geoLab. The downloaded district identifiers are geoBoundaries IDs, not LGD
codes. Check the resulting district list against the current Local Government
Directory before making official administrative-count claims.

## Acquire actual weather data

ERA5 requires a Copernicus CDS account, dataset licence acceptance and API
credentials. Configure `~/.cdsapirc` or the ignored local `.env` file as
described in `docs/ERA5_INGESTION.md`. NOAA GFS is public.

```bash
python -m india_weather.ingestion.era5_ingestor
python -m india_weather.ingestion.gfs_ingestor
python scripts/validate_era5.py
python scripts/validate_gfs.py
```

Large NetCDF/GRIB2 payloads and credentials are not committed to Git. Retain
representative real provider files with their sidecars and manifests in a
versioned release artifact when available. A clean checkout cannot acquire ERA5
without the operator's own CDS credentials.

## Run the product and analytics

```bash
python -m india_weather.pipeline --strict
python scripts/build_analytics.py
```

Expected outputs include Silver grid Parquet, district/state Gold Parquet,
latest-as-of forecast and best-reanalysis tables, plus four CSV analytics
summaries under `data/processed/analytics/`.

Forecast-versus-ERA5 error is a model-to-model comparison. ERA5 is not station
truth; do not label this station-verified forecast accuracy.

## Reproduce correction and late-arrival scenarios

```bash
python scripts/run_scenarios.py
```

The deterministic examples under `examples/scenarios/` demonstrate that
ERA5T and final ERA5 coexist, final is preferred, late forecast records are
retained, and as-of selection excludes records not yet ingested at the cutoff.
These fixtures are synthetic and are not actual meteorological observations.

## Quality checks

```bash
pytest -q
```

Before submission, retain the test output, strict Bronze validator reports,
pipeline report, analytics report and boundary manifest. Check state/district
coverage against official administrative references and document the selected
boundary vintage.
