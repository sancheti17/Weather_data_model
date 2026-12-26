# Weather_data_model
# India Weather Intelligence Platform 🌦️
### A Reliable Hourly Weather Data Product for Indian States and Districts

[![Python](https://img.shields.io/badge/Python-3.10%2B-blue)](https://www.python.org/)
[![Data Engineering](https://img.shields.io/badge/Domain-Data%20Engineering-orange)]()
[![Weather](https://img.shields.io/badge/Data-ERA5%20%7C%20GFS-green)]()

## 📌 Project Overview

The **India Weather Intelligence Platform** is a weather data engineering project designed to build a reliable, scalable and reproducible hourly weather dataset for Indian states and districts.

The platform combines historical weather reanalysis data and numerical weather forecasts to provide geographically aggregated weather information at three levels:

- **Grid Level:** Weather observations and forecasts at individual geographical grid points.
- **District Level:** Hourly weather aggregated across Indian administrative districts.
- **State Level:** Hourly weather aggregated across state boundaries.

The project focuses on building a trustworthy data pipeline that handles different weather data formats, geographical boundaries, overlapping forecast runs, preliminary data revisions and data quality issues.

### 🎯 Project Objectives

1. Acquire hourly historical weather reanalysis and forecast data for three Indian states over a seven-day period.
2. Transform gridded weather information into district-level and state-level datasets.
3. Support weather queries for arbitrary geographical coordinates.
4. Maintain forecast history to compare predictions against actual reconstructed weather.
5. Implement reliable data processing with duplicate prevention, late-arriving data handling and source revisions.

## 🗺️ Geographic Coverage

The project covers three Indian states representing different geographical characteristics:

| State | Geographical characteristics | Purpose |
|---|---|---|
| Maharashtra | Large coastal state | Urban and coastal weather analysis |
| Goa | Small coastal state | Small-area and coastal grid aggregation |
| Sikkim | Hilly state | Complex terrain and elevation-related challenges |

District boundaries are used as the geographical reference for aggregating weather grid cells.

## 🌐 Data Sources

The platform uses two primary categories of meteorological data.

### 1. ERA5 – Historical Weather Reanalysis

**Source:** [Copernicus Climate Data Store](https://cds.climate.copernicus.eu/)

ERA5 provides hourly historical weather information generated through numerical weather modelling and data assimilation.

It is used to represent reconstructed historical atmospheric conditions.

### 2. NOAA GFS – Weather Forecasts

**Source:** [NOAA Global Forecast System](https://www.ncei.noaa.gov/products/weather-climate-models/global-forecast)

GFS provides numerical weather predictions through multiple forecast initialization runs.

The platform retains different forecast runs for the same valid hour, enabling forecast comparison and historical forecast evaluation.

### 3. Administrative Boundaries

District and state boundary datasets are used to map weather grid cells to administrative regions.

The boundary dataset's source, licence, version and acquisition date should be recorded to maintain geographical reproducibility.

## 🌡️ Weather Variables

The target weather model includes the following variables:

| Variable | Description | Target Unit |
|---|---|---|
| Temperature (2m) | Near-surface air temperature | °C |
| Dewpoint (2m) | Near-surface dewpoint temperature | °C |
| Relative Humidity | Atmospheric moisture level | % |
| Wind Speed (10m) | Near-surface wind speed | m/s |
| Wind Speed (100m) | Wind speed at 100 metres | m/s |
| Precipitation | Precipitation amount | mm/hour |
| Cloud Cover | Cloud coverage | % |
| GHI | Global Horizontal Irradiance | W/m² |

Source-specific units, accumulation periods and time conventions are normalized during processing.

## 🏗️ System Architecture

The platform follows a Medallion Architecture consisting of Bronze, Silver and Gold data layers.

```text
          WEATHER DATA SOURCES
       ┌──────────┬───────────┐
       │  ERA5    │   GFS     │
       │Reanalysis│ Forecasts │
       └────┬─────┴─────┬─────┘
            │           │
            ▼           ▼
       ┌──────────────────────┐
       │    BRONZE LAYER      │
       │  Raw Data Storage    │
       │ GRIB / NetCDF / JSON │
       └──────────┬───────────┘
                  │
                  ▼
       ┌──────────────────────┐
       │    SILVER LAYER      │
       │ Data Cleaning        │
       │ Unit Normalization   │
       │ Quality Validation   │
       │ Timestamp Alignment │
       └──────────┬───────────┘
                  │
                  ▼
       ┌──────────────────────┐
       │  GEOSPATIAL ENGINE   │
       │ Grid-to-District     │
       │ Spatial Aggregation  │
       │ Point Interpolation  │
       └──────────┬───────────┘
                  │
                  ▼
       ┌──────────────────────┐
       │     GOLD LAYER       │
       │ District Weather    │
       │ State Weather       │
       │ Point Weather       │
       │ Forecast History    │
       └──────────┬───────────┘
                  │
                  ▼
       ┌──────────────────────┐
       │ ANALYTICS & QUERIES  │
       │ Forecast Accuracy   │
       │ Weather Analysis    │
       │ Historical Comparison│
       └──────────────────────┘
```

### Bronze Layer – Raw Data

- Stores original downloaded ERA5 and GFS files.
- Preserves source metadata, forecast initialization timestamps and file versions.
- Maintains original data for reproducibility and reprocessing.

### Silver Layer – Cleaned Data

- Normalizes weather variables and measurement units.
- Aligns timestamps and time zones.
- Handles missing values and invalid observations.
- Separates forecast initialization time from forecast valid time.
- Performs data quality checks.

### Gold Layer – Curated Data

Produces analytical datasets at different geographical levels:

- Hourly district-level weather.
- Hourly state-level weather.
- Point-based weather for arbitrary coordinates.
- Historical forecast records with initialization and valid timestamps.

## 📍 Geospatial Processing

Weather datasets are generally provided as gridded geographical information rather than administrative district-level measurements.

The platform uses geospatial processing to convert grid-level weather into district and state-level weather.

The proposed approach includes:

1. Loading district and state boundaries using GeoJSON.
2. Extracting weather grid coordinates.
3. Intersecting grid cells with administrative polygons.
4. Calculating spatial overlap weights.
5. Aggregating weather variables using area-weighted averages.

For a weather variable \(X\), the area-weighted average is:

\[
X_{region} = \frac{\sum_i X_i A_i}{\sum_i A_i}
\]

Where:

- \(X_i\) = Weather value for grid cell \(i\).
- \(A_i\) = Area of grid cell \(i\) overlapping the region.

Special consideration is given to small districts, coastal regions and hilly terrain.

For point-based queries, the platform can use nearest-neighbour or bilinear interpolation to retrieve weather values from surrounding grid cells.

## ⏱️ Forecast Version Management

One of the important aspects of this project is managing overlapping forecast runs.

Different forecast initialization runs can predict weather for the same valid timestamp.

Instead of overwriting earlier predictions, the platform preserves forecast history.

Each forecast record maintains:

| Field | Description |
|---|---|
| source | Weather data provider |
| model | Forecast model name |
| run_time | Forecast initialization timestamp |
| valid_time | Timestamp for which weather is predicted |
| lead_hour | Forecast lead time |
| region_id | District or geographical identifier |
| temperature | Predicted temperature |
| ingestion_time | Time the record entered the pipeline |

This enables:

- Comparison of forecasts from different runs.
- Identification of the latest available forecast.
- Historical forecast accuracy analysis.
- Reproducible evaluation using only information available at a given point in time.

Late-arriving forecast runs are retained without allowing older runs to overwrite newer preferred forecasts.

## 🔄 Data Quality and Reliability

The pipeline is designed to handle common data engineering challenges.

| Scenario | Handling Strategy |
|---|---|
| Duplicate ingestion | Deterministic keys and idempotent upserts |
| Missing observations | Missing-value detection and quality flags |
| Invalid weather values | Range and consistency validation |
| Preliminary reanalysis | Preserve preliminary and final versions |
| Revised reanalysis | Retain revision history and preferred version |
| Overlapping forecasts | Maintain separate forecast runs |
| Late-arriving forecasts | Preserve original run timestamps |
| Pipeline failure | Restartable processing and ingestion tracking |

The objective is to maintain data lineage, traceability and reproducibility throughout the pipeline.

## 🛠️ Technology Stack

| Technology | Purpose |
|---|---|
| Python | Pipeline development |
| Pandas | Tabular data processing |
| Xarray | Multidimensional weather data processing |
| GeoPandas | Geospatial processing |
| Shapely | Spatial intersection and geometry operations |
| cfgrib / ecCodes | GRIB data processing |
| NetCDF4 | NetCDF data processing |
| Parquet | Efficient analytical data storage |
| DuckDB | Local analytical querying |

## 📂 Project Structure

The intended logical organization is:

```text
Weather_data_model/
│
├── data/
│   ├── bronze/
│   │   ├── era5/
│   │   ├── gfs/
│   │   └── boundaries/
│   │
│   ├── silver/
│   │   └── weather_grid/
│   │
│   └── gold/
│       ├── district_weather/
│       ├── state_weather/
│       └── forecast_weather/
│
├── src/
│   ├── ingestion/
│   ├── processing/
│   ├── geospatial/
│   ├── validation/
│   ├── storage/
│   └── analytics/
│
├── tests/
├── config/
├── requirements.txt
├── main.py
└── README.md
```

*This is the intended logical structure; update the tree to match the actual repository files.*

## 🚀 Getting Started

### Prerequisites

- Python 3.10 or later.
- Git.
- Access to the ERA5 data through the Copernicus Climate Data Store.
- Internet access for acquiring source datasets.

### 1. Clone the Repository

```bash
git clone https://github.com/sancheti17/Weather_data_model.git

cd Weather_data_model
```

### 2. Create a Virtual Environment

```bash
python -m venv venv
```

Activate the environment:

**Windows**

```bash
venv\Scripts\activate
```

**Linux / macOS**

```bash
source venv/bin/activate
```

### 3. Install Dependencies

```bash
pip install -e .
```

### 4. Configure Data Sources

Configure the required credentials and data acquisition settings for ERA5 and the required source endpoints for GFS.

Keep API credentials and configuration secrets outside version control.

### 5. Execute the Pipeline

Use the project's configured entry point to execute ingestion, processing, validation and aggregation.

```bash
india-weather
```

To rebuild Silver and Gold from existing Bronze artifacts without provider calls:

```bash
india-weather --skip-ingest
```

Use `india-weather --strict` to fail if any planned GFS resource is unavailable. See [`docs/PROCESSING_PIPELINE.md`](docs/PROCESSING_PIPELINE.md) for processing details and correction/late-run demonstrations.

## 📊 Analytical Use Cases

The curated datasets can support several analytical applications:

**1. Historical Weather Analysis**
- Identify the hottest hours across districts.
- Analyze rainfall and precipitation patterns.
- Compare temperature variations across states.

**2. Forecast Accuracy Analysis**

Compare forecast predictions against historical reanalysis values using Mean Absolute Error (MAE).

\[
MAE = \frac{1}{n}\sum_{i=1}^{n}|F_i-A_i|
\]

Where:

- \(F_i\) = Forecast value.
- \(A_i\) = Reanalysis value.

Forecast accuracy can be analyzed by district, forecast lead time and initialization run.

**3. Renewable Energy Applications**
- Solar generation potential using GHI.
- Wind energy potential using wind speed at 100m.
- Weather-driven renewable energy analysis.

**4. Electricity Demand Analysis**
- Temperature-driven cooling demand.
- Regional weather patterns affecting electricity consumption.
- Weather-based demand forecasting features.

## 🧪 Testing and Reproducibility

Run the unit suite with `pytest -q`. GitHub Actions runs the same suite on pushes and pull requests. The processing implementation and repeatable correction/late-run walkthrough are described in [`docs/PROCESSING_PIPELINE.md`](docs/PROCESSING_PIPELINE.md).

The pipeline should be validated through reproducible test scenarios:

1. **Idempotency Test:** Run the same ingestion process multiple times and verify that duplicate records are not created.
2. **Reanalysis Correction Test:** Replace preliminary weather values with final revised values while preserving revision history.
3. **Late Forecast Test:** Ingest an older forecast run after a newer run and verify that forecast selection remains correct.
4. **Data Quality Test:** Validate missing values, invalid measurements, timestamps and geographical mappings.

Downloaded sample datasets should be included or made available with the project so the pipeline can be reproduced without relying entirely on live data sources.

## ⚠️ Limitations and Assumptions

- Reanalysis data represents reconstructed historical weather and is not equivalent to direct station observations.
- Forecast accuracy depends on the forecast model, lead time and geographical conditions.
- Spatial aggregation can smooth local weather variations.
- Coastal districts may contain both land and ocean grid cells.
- Mountainous terrain can introduce elevation-related differences not fully represented by gridded datasets.
- District boundaries may change over time; geographical results are dependent on the selected boundary version.
- Forecast and reanalysis values may differ due to model resolution, temporal aggregation and measurement conventions.

## 🔮 Future Enhancements

- Extend geographical coverage to all Indian states.
- Introduce automated scheduled data acquisition.
- Build an API for point, district and state weather queries.
- Develop an interactive weather analytics dashboard.
- Integrate population-weighted weather aggregation.
- Add an AI-powered assistant to answer weather-related questions using curated datasets and source-quality metadata.

## 👨‍💻 Author

**Sancheti17**

GitHub: [@sancheti17](https://github.com/sancheti17)

---

*This project is developed as a data engineering solution focused on reliable weather data acquisition, processing, geospatial aggregation, forecast version management and analytical data products.*

## Assignment reproducibility additions

The repository includes scripts to prepare versioned geoBoundaries ADM1/ADM2
inputs, generate deterministic revision/late-arrival scenario examples, and
build analytical summaries from real Gold outputs.

```bash
python scripts/download_boundaries.py
python scripts/run_scenarios.py
python -m india_weather.pipeline --strict
python scripts/build_analytics.py
pytest -q
```

See [Assignment completion guide](docs/ASSIGNMENT_COMPLETION.md). Scenario CSVs
are explicitly synthetic demonstrations, not observed weather. Actual ERA5/GFS
Bronze samples must be acquired from the providers; ERA5 requires user-supplied
Copernicus CDS credentials. Boundary files are generated locally and include a
provenance/checksum manifest.
