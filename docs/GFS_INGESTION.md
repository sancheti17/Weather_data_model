# NOAA GFS Forecast Ingestion (Bronze Layer)

Real NOAA Global Forecast System (GFS) 0.25-degree GRIB2 acquisition for
Maharashtra (MH), Goa (GA) and Sikkim (SK). Implemented in
`src/india_weather/ingestion/gfs_ingestor.py`, configured under
`sources.gfs` in `config/settings.yaml`, and validated offline by
`scripts/validate_gfs.py`.

No synthetic or fabricated weather data is used. Every Bronze file is an
original NOAA GRIB2 message payload (either server-side subregion-filtered by
NOMADS or extracted byte-for-byte via HTTP Range from AWS Open Data and
spatially cropped with ecCodes).

---

## 1. Installation

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate
# Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt
```

Required packages used by this module: `requests`, `eccodes`, `numpy`, `PyYAML`.
No credentials are needed: both NOAA endpoints are public.

---

## 2. Verified NOAA products and endpoints

Availability was verified against real GRIB2 files for
`2026-04-01T00:00:00Z` (historical) and `2026-12-25T00:00:00Z` (recent).

| Backend | Endpoint | Coverage | Selection |
|---|---|---|---|
| `aws_s3` (historical) | `https://noaa-gfs-bdp-pds.s3.amazonaws.com/gfs.YYYYMMDD/HH/atmos/gfs.tHHz.pgrb2.0p25.fHHH` and `.idx` | All historical runs (verified 2026-03-29 → 2026-12-25) | Parse `.idx` for exact GRIB message offsets; fetch only required messages via HTTP `Range`; crop locally to the state bbox with ecCodes |
| `nomads` (recent) | `https://nomads.ncep.noaa.gov/cgi-bin/filter_gfs_0p25.pl` | Recent ~10 days only (older dates return HTTP 403 `Request for Old Data`) | Server-side `subregion`, `lev_*`, `var_*` filtering; returns original GRIB2 bytes already cropped to the grid-aligned bbox |

`backend: "auto"` chooses NOMADS for cycles within `nomads_retention_days: 10`
and AWS S3 for older cycles. If NOMADS returns 403 `Request for Old Data` or
404, the ingestor automatically falls back to AWS S3. `backend: nomads` and
`backend: aws_s3` pin a single backend.

GFS 0.25 output cadence: **hourly f000–f120**, then **3-hourly f123–f240**
(f121/f122 are not produced by NOAA). Full GRIB2 files are ~500–550 MB; `.idx`
files are ~30–42 KB. Fetching only needed messages keeps a single state/lead
download to a few kilobytes after cropping (e.g. ~14–19 KB for 12 variables).

---

## 3. Verified variable inventory

`name` is the NOMADS filter / `.idx` ABI name; `short_name` is the ecCodes
GRIB2 name. `statistic` controls which of NOAA's duplicate/period messages is
selected.

| Target field | GFS ABI `name` | Level (`NOMADS` / `.idx`) | ecCodes `short_name` | Units | Statistic / semantics |
|---|---|---|---|---|---|
| 2 m temperature | `TMP` | `2 m above ground` | `2t` | K | instant (pdt 0) |
| 2 m dewpoint | `DPT` | `2 m above ground` | `2d` | K | instant (pdt 0) |
| 2 m relative humidity | `RH` | `2 m above ground` | `2r` | % | instant (pdt 0) |
| 10 m wind u | `UGRD` | `10 m above ground` | `10u` | m s**-1 | instant (pdt 0) |
| 10 m wind v | `VGRD` | `10 m above ground` | `10v` | m s**-1 | instant (pdt 0) |
| 100 m wind u | `UGRD` | `100 m above ground` | `u` (some ecCodes builds: `100u`) | m s**-1 | instant (pdt 0), `heightAboveGround=100` |
| 100 m wind v | `VGRD` | `100 m above ground` | `v` (some ecCodes builds: `100v`) | m s**-1 | instant (pdt 0), `heightAboveGround=100` |
| Wind gust | `GUST` | `surface` | `gust` | m s**-1 | instant (pdt 0) |
| Precipitation | `APCP` | `surface` | `tp` | kg m**-2 (= mm) | `period_accum` (pdt 8, `accum`) |
| Downward shortwave radiation | `DSWRF` | `surface` | `sdswrf` | W m**-2 | `period_avg` (pdt 8, `avg`) |
| Total cloud cover | `TCDC` | `entire atmosphere` | `tcc` | % | instant preferred (pdt 0; NOAA also emits a period average) |
| Mean sea level pressure | `PRMSL` | `mean sea level` | `prmsl` | Pa | instant (pdt 0) |

### Unsupported / absent in GFS 0.25

These are **not** silently fabricated; downstream layers must not assume they
exist in GFS:

- Direct **GHI / DNI / DHI** variables. `DSWRF` (`sdswrf`) is the GHI-relevant
  downward shortwave flux; it is all-sky surface downward shortwave radiation.
- Cloud fraction on a 0–1 scale. GFS `TCDC` is **percent** (divide by 100 when
  converting to 0–1 fraction).
- ERA5-style **cumulative J m**-2** shortwave radiation (`ssrd`). GFS `DSWRF` is
  already a time-averaged W m**-2** flux.
- Hourly forecast steps beyond **f120**; f123–f240 are 3-hourly.

---

## 4. Cumulative precipitation and radiation handling

### `APCP` / `tp` (accumulation)

NOAA publishes **two** APCP messages for longer leads, e.g. at f120:

1. `114-120 hour acc fcst` — accumulation over the **6-hour period** leading to
   the valid time.
2. `0-5 day acc fcst` — accumulation **since run initialization** (120 h).

The ingestor prefers **hour-based period accumulations** (`_period_priority`),
so `114-120 hour acc fcst` is chosen, never the multi-day total. The
`stepRange` is recorded in `grib_messages` sidecar metadata.

Conversion to an hourly precipitation rate in the Silver layer:

```
hourly_rate_mm_per_hour = accumulated_mm / hours_in_stepRange
```

or, when using cumulative-since-run-start fields (not the default here),
successive differences of the cumulative totals. `f000` is an analysis step
and has no APCP/DSWRF messages; that is expected and handled explicitly.

### `DSWRF` / `sdswrf` (averaged flux)

pdt 8 with `typeOfStatisticalProcessing = average`, e.g.
`0-1 hour ave fcst`, `114-120 hour ave fcst`. The value is **already an
averaged flux in W m**-2** — do not divide by 3600. For a period energy total
in J m**-2**, multiply by the number of hours in `stepRange` × 3600:

```
energy_J_m2 = mean_flux_W_m2 * (stepRange_hours * 3600)
```

---

## 5. Run and lead-time plan

Default `sources.gfs.ingestion` settings:

- `cycles_utc: [0]` — one 00 UTC run per day (satisfies "at least one
  forecast run/day at 00 UTC"). Set `[0, 6, 12, 18]` for all cycles.
- `pre_run_days: 3` — begin 3 days before the target window.
- `min_lead_hours: 72` — at least 3 days of forecast lead for every run.
- `cover_target_plus_min_lead: true` — target `max(72, hours_to_target_end + 72)`,
  capped at `max_lead_hours: 240`.

For the default window `2026-04-01T00:00:00Z` → `2026-04-07T23:00:00Z`, this
produces **10 runs** (00 UTC on 2026-03-29 through 2026-04-07):

| Run (00 UTC) | Leads | Range |
|---|---|---|
| 2026-03-29 | 161 | f000–f120 hourly, f123–f240 3-hourly |
| 2026-03-30 | 161 | f000–f120 hourly, f123–f240 3-hourly |
| 2026-03-31 | 161 | f000–f120 hourly, f123–f240 3-hourly |
| 2026-04-01 | 160 | f000–f120 hourly, f123–f237 3-hourly |
| 2026-04-02 | 152 | f000–f120 hourly, f123–f213 3-hourly |
| 2026-04-03 | 144 | f000–f120 hourly, f123–f189 3-hourly |
| 2026-04-04 | 136 | f000–f120 hourly, f123–f165 3-hourly |
| 2026-04-05 | 128 | f000–f120 hourly, f123–f141 3-hourly |
| 2026-04-06 | 120 | f000–f119 hourly |
| 2026-04-07 | 96  | f000–f095 hourly (≥72 h ahead) |

Every run has ≥ f072 coverage. A full backfill across 3 states is roughly
~4,300 run×lead×state files (~18–25 GB of cropped GRIB2); run it in batches
using `--runs` / `--max-lead` if bandwidth or disk is constrained.

---

## 6. Bronze layout, metadata and duplicate detection

```
data/raw/gfs/
├── gfs_manifest.json
└── run=2026040100/
    └── f001/
        └── state=MH/
            ├── gfs_0p25_2026040100_f001_MH.grib2
            └── gfs_0p25_2026040100_f001_MH.grib2.meta.json
```

Each `.meta.json` sidecar records: `source` (`GFS`), `model` (`gfs_0p25`),
`initialization_time_utc`, `forecast_lead_hours`, `valid_time_utc`, `file_url`
(and `idx_url`, `source_byte_ranges` with byte offsets and SHA-256 for AWS S3,
or `request_params` for NOMADS), `ingestion_timestamp_utc`, `dedup_key`,
`size_bytes`, `sha256`, `backend`, `crop_bbox`, `max_value_delta`, and full
`grib_messages` descriptors (short name, level, units, step range, step type,
min/max values).

**Dedup identity** is `(source="GFS", model, init_time_utc, lead_hours)` — a
SHA-256 of those four fields. Re-running ingestion verifies SHA-256 and size
against the sidecar and skips intact duplicates without any HTTP request.
Corrupt/partial artifacts are moved to `*.incomplete-<timestamp>` rather than
deleted. Immutable run paths mean a newer run never overwrites an older run;
the Silver layer selects `forecast_latest_as_of` from the manifest.

**Reliability:** atomic `.part` writes + `os.replace`, exponential backoff with
jitter for transient network errors / 408 / 429 / 5xx (configured by
`max_retries`, `backoff_seconds`, `backoff_multiplier`,
`max_backoff_seconds`), explicit non-retry 404 recording, and automatic
NOMADS → AWS S3 fallback. Incomplete HTTP Range responses and malformed GRIB2
headers are rejected.

---

## 7. Execution instructions

Preview the plan (no network, no writes):

```bash
python -m india_weather.ingestion.gfs_ingestor --dry-run
python -m india_weather.ingestion.gfs_ingestor --dry-run --runs 2 --max-lead 6
```

Small smoke test against real NOAA data (2 runs, 3 states leads f000–f006):

```bash
python -m india_weather.ingestion.gfs_ingestor --runs 2 --max-lead 6 --backend aws_s3
```

Full default historical backfill (10 runs × all leads × MH/GA/SK):

```bash
python -m india_weather.ingestion.gfs_ingestor --backend auto
```

Restrict states or force a backend:

```bash
python -m india_weather.ingestion.gfs_ingestor --states MH,GA --backend nomads
python -m india_weather.ingestion.gfs_ingestor --start-date 2026-04-01 --end-date 2026-04-03 --strict
```

Configuration precedence: **process environment > `.env` > `config/settings.yaml`**
(e.g. `WEATHER_RAW_DIR`, `WEATHER_STATES`, `WEATHER_START_DATE`,
`WEATHER_END_DATE`). See `docs/CONFIGURATION.md` for the full list.

Offline Bronze validation:

```bash
python scripts/validate_gfs.py
python scripts/validate_gfs.py --state MH --runs 2 --max-lead 6 --strict
python scripts/validate_gfs.py --json > gfs_validation_report.json
```

---

## 8. Real-data verification performed

- AWS S3 `.idx` + HTTP Range + ecCodes crop, 2026-04-01T00Z f000/f001/f120 for
  MH: 10, 12 and 12 GRIB2 messages respectively; f120 selected
  `114-120 hour acc fcst` (`tp`, kg m**-2) and `114-120 hour ave fcst`
  (`sdswrf`, W m**-2); 100 m `u`/`v` retained with `heightAboveGround=100`.
- NOMADS filtered subregion, 2026-12-25T00Z f001 for MH/GA/SK: 12 canonical
  messages each after removing duplicate APCP/TCDC period/cumulative fields.
- Idempotent re-run with a no-network HTTP session: duplicate skipped with zero
  HTTP calls.
- `pytest -q`: 64 passed on `main` + GFS (70 passed when combined with the ERA5
  ingestion branch), including 24 GFS offline tests using real ecCodes-encoded
  GRIB2 fixtures and a fake HTTP session.
