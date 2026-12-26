# Demo Video Script — India Weather Intelligence Platform

**Runtime:** 8–10 minutes (5-minute cutdown notes at the end)
**Audience:** reviewers/evaluators of the assignment
**Promise of the video:** show a complete, trustworthy pipeline — raw ERA5/GFS
downloads → standardized hourly Silver grids → area-weighted district/state
Gold weather — with the reliability problems (accumulations, revisions,
overlapping forecasts, coastal/mountain geography) handled explicitly.

> Presenter automation: `scripts/run_demo.ps1` runs the safe, no-download demo
> commands step-by-step with pauses. VS Code launch configs are in `.vscode/`.

---

## 0. Before you record (checklist)

1. Open the repo in VS Code: `File → Open Folder → Weather_data_model`.
2. Terminal → New Terminal (PowerShell). Create and activate the venv, install deps:
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\Activate.ps1
   python -m pip install -r requirements.txt
   $env:PYTHONPATH = "$PWD\src"   # this repo has no packaging metadata; src must be on PYTHONPATH
   ```
3. Sanity-check once (also Scene 7 on camera):
   ```powershell
   python -m pytest -q
   ```
4. Recording settings: integrated terminal on the right, editor on the left,
   font size ≥ 16, zoom 150%, hide personal files/notifications, `git status` clean.
5. Optional live data: GFS needs no credentials. ERA5 needs CDS credentials
   (`~/.cdsapirc` or `CDSAPI_URL`/`CDSAPI_KEY` in `.env` — never show the key,
   never commit it). District GeoJSON goes in `data/external/` per
   `config/settings.yaml → geography`. If either is unavailable, use the
   "offline path" flagged in each scene — the test suite demos everything else.

---

## Scene 1 — The problem (0:00–0:45)

*On screen:* title slide or `README.md` overview. *Say:*

> "Weather models don't give us districts — they give us grids. Power demand,
> solar and wind planning need hourly weather for every district in
> Maharashtra, Goa and Sikkim, from two very different sources: ERA5
> reanalysis for history, and NOAA GFS forecasts — where the same valid hour
> may be forecast many times, and early data gets revised later. This project
> builds that trustworthy product: Bronze raw archive, standardized Silver
> grids, and Gold district/state weather, 168 hours, in seven days of April 2026."

## Scene 2 — Architecture map (0:45–1:45)

*On screen:* explorer tree; open `DESIGN.md` §4/§7 briefly. *Say:*

> "Medallion architecture. Bronze stores original files immutably with
> checksums — nothing is ever overwritten. Silver standardizes units,
> timestamps and accumulations per grid cell. Gold aggregates to districts
> and states with exact area weights. The canonical grain everywhere is
> geography × valid time × source × run time × version, so preliminary ERA5T
> and later final ERA5 coexist, and every forecast run is kept for audit."

## Scene 3 — Configuration is the contract (1:45–2:30)

*On screen:* `config/settings.yaml` — `scope.states` (MH/GA/SK with bboxes),
`scope.time_window` (2026-04-01 → 2026-04-07T23:00Z, 168 hours), sources,
`processing.aggregation`. *Say:*

> "One YAML file is the single source of truth — states, window, variables,
> storage paths. Environment variables override it; secrets never live here.
> Change the window or states in one place and every layer follows."

## Scene 4 — Bronze: real data, idempotent (2:30–4:00)

*On screen:* `src/india_weather/ingestion/gfs_ingestor.py`, then terminal.
*Say:*

> "GFS comes from NOAA — NOMADS for recent runs, AWS S3 with byte-range
> requests for history, automatically falling back. Ten 00-UTC runs cover the
> window at hourly steps to f120, then 3-hourly. Every file gets a SHA-256
> sidecar; re-running downloads nothing twice. ERA5 mirrors this per-day from
> Copernicus, version-scoped so ERA5T and final ERA5 never overwrite each other."

```powershell
# Safe, no-download plan (show this live):
$env:PYTHONPATH = "$PWD\src"
python -m india_weather.ingestion.gfs_ingestor --dry-run --states MH --max-lead 6
# Real smoke download (optional, needs network):
python -m india_weather.ingestion.gfs_ingestor --states MH --max-lead 6
python -m india_weather.ingestion.era5_ingestor   # needs CDS credentials
```

## Scene 5 — Silver: standardization and the accumulation trap (4:00–5:30)

*On screen:* `processing/transforms.py` header, then `silver.py` CLI. *Say:*

> "This is where naive pipelines silently corrupt data. ERA5 precipitation is
> metres accumulated over the hour ending at valid time; its radiation is
> joules per square metre — divide by 3600 for watts. GFS precipitation is a
> period accumulation — 12 mm over hours 114–120 is 2 mm per hour, not 12 —
> while GFS radiation is already an averaged flux. We classify each field's
> interval from its GRIB step metadata before converting, keep raw values and
> units beside every standardized value, and flag — never interpolate —
> missing or invalid cells."

```powershell
python -m india_weather.processing.silver --dry-run
python -m india_weather.processing.silver --source GFS --state MH
# Inspect one output:
python -c "import pandas as pd; df=pd.read_parquet('data/processed/silver/source=GFS/product=forecast/state_code=MH/version=gfs_oper/<file>.parquet'); print(df[['valid_time_utc','run_time_utc','lead_hours','t2m_c','precip_mm_hr','ghi_wm2','qc_flags']].head())"
```

## Scene 6 — Geospatial Gold: area weighting done right (5:30–7:00)

*On screen:* `geospatial/weights.py` docstring, `aggregate.py`, then outputs.
*Say:*

> "Grid centres become cells, intersected with district polygons in EPSG:7755,
> an equal-area CRS for India — areas in square kilometres, never degrees.
> District weather is the intersection-weighted mean; wind is averaged as
> U/V components and only then turned into speed and direction. Coastal cell
> parts outside the land polygon contribute nothing. Districts smaller than a
> cell — think Goa, or Sikkim's terrain-smoothed districts — are flagged, and
> a district with no intersecting cell falls back to the nearest centre,
> explicitly flagged, never silently zero-filled. State weather is computed
> from the same underlying cells, and coverage validation proves every
> district has all 168 hours."

```powershell
python -m india_weather.geospatial.pipeline --dry-run `
  --district-boundaries data/external/india_districts.geojson `
  --boundary-version datameet_lgd --state MH,GA,SK
python -m india_weather.geospatial.pipeline `
  --district-boundaries data/external/india_districts.geojson `
  --boundary-version datameet_lgd --state MH,GA,SK --strict
# Outputs: data/processed/gold/district_weather.parquet
#          data/processed/gold/state_weather.parquet
#          data/processed/gold/spatial_weights.parquet  (+ spatial_manifest.json)
```

## Scene 7 — Reliability views + live tests (7:00–9:00)

*On screen:* `processing/selection.py`, then run tests live. *Say:*

> "Because all runs are retained, two deterministic views answer the audit
> questions: 'what was the forecast at the time' — latest run at or before a
> given moment — and 'best reanalysis' — final ERA5 preferred over ERA5T.
> Everything you've seen is covered by offline tests with synthetic NetCDF
> and real ecCodes GRIB fixtures, so the demo is reproducible without
> downloading a thing."

```powershell
python -m pytest -q
```

## Scene 8 — Close: limitations and next steps (9:00–9:45)

*Say:*

> "Honest limitations: 0.25° grids smooth urban heat and terrain effects —
> Sikkim needs elevation-aware downscaling next; boundaries must be dropped
> in and versioned; and the top-level `india_weather.pipeline` orchestrator in
> `pipeline.py` is still a scaffold — today the layers are invoked as the
> three CLIs shown. The data model, weights artifact and validation
> scaffolding are designed so that orchestration, station bias-correction and
> a query API slot in without redesign. Thank you."

**5-minute cutdown:** Scenes 1, 4 (dry-run only), 5, 6, 7 (tests), 8. Skip the
live GFS download and the config tour.

---

## Running everything in VS Code

Works identically in the integrated terminal (`Ctrl+\``). The repo commits
`.vscode/launch.json` (Run & Debug panel: Silver build, Gold build, GFS
ingestion, pytest) and `.vscode/tasks.json` (Terminal → Run Task →
`pytest` / `silver --dry-run` / `gold --dry-run`).

| Step | Command (PowerShell, repo root) |
|---|---|
| Setup | `.venv\Scripts\Activate.ps1` then `python -m pip install -r requirements.txt` |
| Make imports work | `$env:PYTHONPATH = "$PWD\src"` |
| Config check | `python -c "from india_weather.config import load_settings; s=load_settings(); print(s.state_codes, s.expected_hours)"` |
| GFS Bronze | `python -m india_weather.ingestion.gfs_ingestor --dry-run --states MH,GA,SK` (drop `--dry-run` to download) |
| ERA5 Bronze | `python -m india_weather.ingestion.era5_ingestor` (needs CDS credentials) |
| Silver | `python -m india_weather.processing.silver --source GFS --state MH` |
| Gold | `python -m india_weather.geospatial.pipeline --district-boundaries data/external/india_districts.geojson --strict` |
| Tests | `python -m pytest -q` |
| Presenter mode | `.\scripts\run_demo.ps1` (pauses between safe steps) |

## Troubleshooting (show if asked)

| Symptom | Fix |
|---|---|
| `ModuleNotFoundError: india_weather` | `$env:PYTHONPATH = "$PWD\src"` in this terminal |
| `ModuleNotFoundError: geopandas / cfgrib` | `python -m pip install -r requirements.txt` inside the activated venv |
| ERA5 auth errors | Put credentials in `~/.cdsapirc` or `.env` (`CDSAPI_URL`/`CDSAPI_KEY`); never commit them |
| Gold pipeline: boundary file not found | Download DataMeet/LGD district GeoJSON to `data/external/india_districts.geojson` and set `geography.boundary_version` |
| Validation `--strict` fails | Read `spatial_manifest.json → *_validation_rows`; missing districts/hours are listed per geography |
| Parquet errors | Ensure `pyarrow>=15` is installed (in requirements.txt) |

## Anticipated questions (30-second answers)

- *Why not a simple average of cell centres?* District borders cut cells
  unevenly; intersection areas in an equal-area CRS are the unbiased weights.
- *Why keep every forecast run?* Backtests must use only information available
  at the time; `forecast_latest_as_of` reproduces that safely.
- *How do you handle a district with no grid cell?* Flagged nearest-centre
  fallback (bounded distance), or missing if fallback is disabled — never fabricated.
- *What's not done?* End-to-end orchestrator CLI, DEM-based terrain correction
  for Sikkim, IMD station bias correction.
