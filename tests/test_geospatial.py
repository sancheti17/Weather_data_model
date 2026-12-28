"""Offline tests for geospatial grid->district/state aggregation (no network)."""

from __future__ import annotations

import json
from pathlib import Path

import geopandas as gpd
import numpy as np
import pandas as pd
import pytest
from shapely.geometry import Polygon

from india_weather.geospatial.aggregate import (
    aggregate_grid_to_geographies,
    validate_coverage,
)
from india_weather.geospatial.boundaries import (
    dissolve_states,
    filter_states,
    load_boundaries,
    load_boundaries_pair,
)
from india_weather.geospatial.pipeline import build_gold
from india_weather.geospatial.weights import build_grid_cells, compute_weights
from india_weather.processing.aggregate import aggregate_to_states
from india_weather.processing.selection import (
    select_forecast_latest_as_of,
    select_reanalysis_best,
)
from india_weather.utils.exceptions import ProcessingError

TIMES = pd.date_range("2026-04-01T00:00:00Z", periods=2, freq="h")


def _box(w, s, e, n):
    return Polygon([(w, s), (e, s), (e, n), (w, n)])


def make_districts() -> gpd.GeoDataFrame:
    """Three MH-like districts over lon 72-75, lat 21-23; D3 has no grid cells."""
    rows = [
        ("D1", "Alpha", "27", "Maharashtra", _box(72.0, 21.0, 73.5, 22.0)),
        ("D2", "Beta", "27", "Maharashtra", _box(73.5, 21.0, 75.0, 22.0)),
        ("D3", "Gamma", "27", "Maharashtra", _box(76.0, 19.0, 76.5, 19.5)),
    ]
    return gpd.GeoDataFrame(
        [(r[0], r[1], r[2], r[3], r[4]) for r in rows],
        columns=["geo_id", "geo_name", "state_id", "state_name", "geometry"],
        geometry="geometry", crs="EPSG:4326",
    ).assign(state_code="MH", boundary_version="test_v1", boundary_source="fixture")


def make_cells() -> gpd.GeoDataFrame:
    # Centres at lon 72.5/73.5/74.5 (spacing 1 deg) x lat 21.25/21.75 (0.5 deg).
    lats = [21.25, 21.75]
    lons = [72.5, 73.5, 74.5]
    return build_grid_cells([lat for lat in lats for _ in lons],
                            [lon for _ in lats for lon in lons])


def make_silver() -> pd.DataFrame:
    cells = make_cells()
    rows = []
    for t in TIMES:
        for _, c in cells.iterrows():
            rows.append({
                "latitude": c["latitude"], "longitude": c["longitude"],
                "valid_time_utc": t, "run_time_utc": pd.NaT, "lead_hours": np.nan,
                "source": "ERA5", "model": "era5_single_levels", "product": "reanalysis",
                "version": "era5_final",
                "ingested_at_utc": pd.Timestamp("2026-04-02T00:00:00Z"),
                "state_code": "MH",
                "t2m_c": 20.0 + (c["longitude"] - 72.5),  # gradient eastwards
                "td2m_c": 10.0, "rh_pct": 50.0,
                "u10_ms": 3.0 if c["longitude"] < 74 else -3.0,
                "v10_ms": 4.0 if c["longitude"] < 74 else -4.0,
                "wind10m_ms": 5.0, "wind10m_dir_deg": 0.0,
                "u100_ms": 0.0, "v100_ms": 0.0, "wind100m_ms": 0.0, "gust_ms": 6.0,
                "precip_mm_hr": 1.0, "ghi_wm2": 100.0, "tcc_pct": 20.0, "msl_hpa": 1010.0,
                "qc_flags": [[]],
            })
    return pd.DataFrame(rows)


class TestBoundaries:
    def test_load_geojson_preserves_ids_and_derives_state_code(self, tmp_path):
        gdf = make_districts()
        path = tmp_path / "districts.geojson"
        cols = gdf.drop(columns=["state_code", "boundary_version", "boundary_source"]).copy()
        cols = cols.rename(columns={"geo_id": "district_lgd_code", "geo_name": "district_name",
                                    "state_id": "state_lgd_code", "state_name": "state_name"})
        cols.to_file(path, driver="GeoJSON")
        loaded = load_boundaries(path, boundary_version="v9")
        assert set(loaded["geo_id"]) == {"D1", "D2", "D3"}
        assert set(loaded["state_code"]) == {"MH"}
        assert set(loaded["boundary_version"]) == {"v9"}

    def test_load_state_file_with_geoboundaries_fields(self, tmp_path):
        # scripts/download_boundaries.py (geoBoundaries gbOpen) state files use
        # boundary_id/state_code/state_name — regression test for Codespaces run.
        gdf = gpd.GeoDataFrame(
            [("MH", "Maharashtra", "IND_MH", _box(72.0, 21.0, 75.0, 22.0))],
            columns=["state_code", "state_name", "boundary_id", "geometry"],
            geometry="geometry", crs="EPSG:4326",
        )
        path = tmp_path / "india_states.geojson"
        gdf.to_file(path, driver="GeoJSON")
        loaded = load_boundaries(path, level="state", boundary_version="gbOpen_2026")
        assert list(loaded["geo_id"]) == ["IND_MH"]
        assert list(loaded["geo_name"]) == ["Maharashtra"]
        assert list(loaded["state_code"]) == ["MH"]

    def test_dissolve_states_unions_districts(self):
        states = dissolve_states(make_districts())
        assert list(states["geo_id"]) == ["27"]
        assert states.to_crs("EPSG:7755").geometry.area.sum() == pytest.approx(
            make_districts().to_crs("EPSG:7755").geometry.area.sum()
        )

    def test_missing_file_and_filter_raise(self, tmp_path):
        with pytest.raises(ProcessingError, match="not found"):
            load_boundaries(tmp_path / "nope.geojson")
        with pytest.raises(ProcessingError, match="No boundaries"):
            filter_states(make_districts(), ["GA"])

    def test_load_pair_without_state_file_dissolves(self, tmp_path):
        path = tmp_path / "d.geojson"
        make_districts().drop(
            columns=["state_code", "boundary_version", "boundary_source"]
        ).rename(columns={"geo_id": "district_lgd_code", "geo_name": "district_name",
                          "state_id": "state_lgd_code"}).to_file(path, driver="GeoJSON")
        _, states = load_boundaries_pair(path)
        assert set(states["state_code"]) == {"MH"}


class TestWeights:
    def test_grid_cell_edges_are_midpoints(self):
        cells = make_cells()
        # lon centres 72.5/73.5/74.5 -> cell spans 72-73, 73-74, 74-75
        bounds = cells.total_bounds
        assert bounds[0] == pytest.approx(72.0) and bounds[2] == pytest.approx(75.0)
        assert bounds[1] == pytest.approx(21.0) and bounds[3] == pytest.approx(22.0)

    def test_intersection_weights_and_coverage(self):
        w = compute_weights(make_districts(), make_cells(), geo_level="district",
                            boundary_version="test_v1")
        d1 = w[w["geo_id"] == "D1"]
        # D1 spans lon 72-73.5: full cell at 72.5, half cell at 73.5.
        assert d1["coverage_fraction"].iloc[0] == pytest.approx(1.0, abs=0.02)
        assert d1["weight_normalized"].sum() == pytest.approx(1.0)
        assert d1["weight_fraction_of_geo"].sum() == pytest.approx(1.0, abs=0.02)
        assert set(d1["agg_method"]) == {"area_weighted"}

    def test_coastal_offshore_clipped_to_land_polygon(self):
        # Coastal district covering only the western half of the 72.5 cell:
        # coverage must be relative to the (land) polygon, not the full cell.
        coastal = gpd.GeoDataFrame(
            [("C1", "Coast", "27", "Maharashtra", _box(72.0, 21.0, 72.5, 22.0))],
            columns=["geo_id", "geo_name", "state_id", "state_name", "geometry"],
            geometry="geometry", crs="EPSG:4326",
        ).assign(state_code="MH", boundary_version="v", boundary_source="f")
        w = compute_weights(coastal, make_cells(), geo_level="district")
        assert w["coverage_fraction"].iloc[0] == pytest.approx(1.0, abs=0.02)
        assert w["weight_fraction_of_geo"].sum() == pytest.approx(1.0, abs=0.02)

    def test_uncovered_district_uses_flagged_nearest_fallback(self):
        w = compute_weights(make_districts(), make_cells(), geo_level="district",
                            boundary_version="test_v1")
        d3 = w[w["geo_id"] == "D3"]
        assert len(d3) == 1
        assert d3["agg_method"].iloc[0] == "nearest"
        assert bool(d3["is_fallback"].iloc[0]) is True
        assert d3["weight_normalized"].iloc[0] == pytest.approx(1.0)
        assert d3["nearest_distance_km"].iloc[0] > 0

    def test_fallback_disabled_leaves_district_unweighted(self):
        w = compute_weights(make_districts(), make_cells(), geo_level="district",
                            nearest_fallback=False)
        assert "D3" not in set(w["geo_id"])


class TestAggregate:
    def _weights_with_grid_meta(self):
        w = compute_weights(make_districts(), make_cells(), geo_level="district",
                            boundary_version="test_v1")
        w["source"], w["model"], w["state_code_w"] = "ERA5", "era5_single_levels", "MH"
        w = w.rename(columns={"state_code": "state_code_w"})
        w["state_code"] = "MH"
        return w

    def test_area_weighted_not_arithmetic_mean(self):
        silver = make_silver()
        w = self._weights_with_grid_meta()
        out = aggregate_grid_to_geographies(silver, w, geo_level="district")
        d1 = out[out["geo_id"] == "D1"].iloc[0]
        # D1: full 72.5 cells (t=20) weight 2/3, half 73.5 cells (t=21) weight 1/3
        assert d1["t2m_c"] == pytest.approx(20.0 * 2 / 3 + 21.0 * 1 / 3, abs=0.05)
        assert d1["geo_type"] == "district"
        assert d1["coverage_fraction"] == pytest.approx(1.0, abs=0.02)
        assert d1["source_cell_count"] >= 4

    def test_wind_vector_mean_not_speed_average(self):
        silver = make_silver()
        # Force D2 cells to opposing winds so vector mean cancels.
        w = compute_weights(dissolve_states(make_districts()), make_cells(),
                            geo_level="state", boundary_version="test_v1")
        for col in ("source", "model"):
            w[col] = "ERA5" if col == "source" else "era5_single_levels"
        out = aggregate_grid_to_geographies(silver, w, geo_level="state")
        row = out.iloc[0]
        # Cells: lon72.5 (3,4), lon73.5 (3,4), lon74.5 (-3,-4), equal areas.
        # Vector mean = (1, 4/3) -> speed 1.67, not the speed average 5.0.
        assert row["wind10m_ms"] == pytest.approx(1.6667, abs=0.05)
        assert row["wind10m_ms"] < 2.5

    def test_missing_values_stay_nan_not_zero(self):
        silver = make_silver()
        silver.loc[silver["longitude"] == 72.5, "t2m_c"] = np.nan
        w = self._weights_with_grid_meta()
        out = aggregate_grid_to_geographies(silver, w, geo_level="district")
        d1 = out[out["geo_id"] == "D1"].iloc[0]
        assert d1["t2m_c"] == pytest.approx(21.0, abs=0.05)  # only valid cells contribute

    def test_state_rollup_from_district_rows(self):
        silver = make_silver()
        w = self._weights_with_grid_meta()
        districts = aggregate_grid_to_geographies(silver, w, geo_level="district")
        district_bnd = make_districts()
        districts["geo_area_km2"] = districts["geo_id"].map(
            district_bnd.set_index("geo_id").to_crs("EPSG:7755").geometry.area
        )
        state = aggregate_to_states(district_rows=districts)
        assert len(state) == 2
        assert set(state["geo_type"]) == {"state"}


class TestValidation:
    def test_missing_district_and_hours_flagged(self):
        silver = make_silver()
        w = compute_weights(make_districts(), make_cells(), geo_level="district",
                            boundary_version="test_v1", nearest_fallback=False)
        for col, val in (("source", "ERA5"), ("model", "era5_single_levels")):
            w[col] = val
        out = aggregate_grid_to_geographies(silver, w, geo_level="district")
        report, summary = validate_coverage(
            out, ["D1", "D2", "D3"], expected_times=TIMES,
            expected_geo_names={"D3": "Gamma"},
        )
        assert summary["missing_geographies"] == ["D3"]
        assert summary["ok"] is False
        assert (report["status"] == "error").any()

    def test_complete_coverage_ok(self):
        silver = make_silver()
        w = compute_weights(make_districts(), make_cells(), geo_level="district",
                            boundary_version="test_v1")
        for col, val in (("source", "ERA5"), ("model", "era5_single_levels")):
            w[col] = val
        out = aggregate_grid_to_geographies(silver, w, geo_level="district")
        _, summary = validate_coverage(out, ["D1", "D2", "D3"], expected_times=TIMES,
                                       min_coverage_fraction=0.0)
        assert summary["observed_geographies"] == 3
        assert summary["missing_geographies"] == []


class TestPipelineAndSelection:
    def test_build_gold_writes_three_parquets(self, tmp_path):
        silver = make_silver()
        districts = make_districts()
        states = dissolve_states(districts)
        manifest = build_gold(silver, districts, states, out_dir=tmp_path / "gold",
                              boundary_version="test_v1",
                              nearest_max_distance_km=None)
        for name in ("district_weather.parquet", "state_weather.parquet",
                     "spatial_weights.parquet", "spatial_manifest.json"):
            assert (tmp_path / "gold" / name).is_file()
        district_df = pd.read_parquet(tmp_path / "gold" / "district_weather.parquet")
        state_df = pd.read_parquet(tmp_path / "gold" / "state_weather.parquet")
        weights_df = pd.read_parquet(tmp_path / "gold" / "spatial_weights.parquet")
        assert set(district_df["geo_id"]) == {"D1", "D2", "D3"}
        assert len(state_df) == 2
        assert {"district", "state"} <= set(weights_df["geo_level"])
        assert manifest["boundary_version"] == "test_v1"
        assert "area_weighted" in manifest["methodology"]
        assert json.loads((tmp_path / "gold" / "spatial_manifest.json").read_text())["district_rows"] > 0

    def test_build_gold_strict_raises_on_missing_coverage(self, tmp_path):
        silver = make_silver()
        districts = make_districts()
        states = dissolve_states(districts)
        with pytest.raises(ProcessingError, match="coverage validation failed"):
            build_gold(silver, districts, states, out_dir=tmp_path / "gold",
                       boundary_version="test_v1", nearest_fallback=False,
                       nearest_max_distance_km=None, strict=True)

    def test_selection_views(self):
        forecast = pd.DataFrame([
            {"geo_type": "district", "geo_id": "D1", "valid_time_utc": TIMES[0],
             "source": "GFS", "run_time_utc": pd.Timestamp("2026-03-31T00:00:00Z"),
             "version": "gfs_oper", "t2m_c": 1.0},
            {"geo_type": "district", "geo_id": "D1", "valid_time_utc": TIMES[0],
             "source": "GFS", "run_time_utc": pd.Timestamp("2026-03-31T12:00:00Z"),
             "version": "gfs_oper", "t2m_c": 2.0},
            {"geo_type": "district", "geo_id": "D1", "valid_time_utc": TIMES[0],
             "source": "GFS", "run_time_utc": pd.Timestamp("2026-04-01T12:00:00Z"),
             "version": "gfs_oper", "t2m_c": 3.0},
        ])
        picked = select_forecast_latest_as_of(forecast, as_of_utc="2026-04-01T00:00:00Z")
        assert picked["t2m_c"].iloc[0] == 2.0

        reanalysis = pd.DataFrame([
            {"geo_type": "district", "geo_id": "D1", "valid_time_utc": TIMES[0],
             "source": "ERA5", "version": "era5t", "t2m_c": 1.0,
             "ingested_at_utc": pd.Timestamp("2026-04-06T00:00:00Z")},
            {"geo_type": "district", "geo_id": "D1", "valid_time_utc": TIMES[0],
             "source": "ERA5", "version": "era5_final", "t2m_c": 2.0,
             "ingested_at_utc": pd.Timestamp("2026-04-02T00:00:00Z")},
        ])
        best = select_reanalysis_best(reanalysis)
        assert best["version"].iloc[0] == "era5_final"
