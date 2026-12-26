"""End-to-end offline tests for Silver normalization and Parquet output.

Uses synthetic ERA5 NetCDF files (xarray/netCDF4) and real ecCodes-encoded
GRIB2 messages (cfgrib) - no network, no fabricated NOAA/CDS downloads.
"""

from __future__ import annotations

import json
from pathlib import Path

import eccodes
import numpy as np
import pandas as pd
import pytest
import xarray as xr

from india_weather.processing import normalize as norm
from india_weather.processing.readers import read_era5, read_gfs
from india_weather.processing.silver import build_silver, discover_bronze
from india_weather.utils.exceptions import ProcessingError


# ---------------------------------------------------------------------------
# Fixture builders
# ---------------------------------------------------------------------------


def make_era5_netcdf(path: Path, *, n_hours: int = 3, start: str = "2026-04-01T00:00:00Z",
                     expver: bool = False) -> Path:
    # NetCDF stores naive UTC timestamps; read_era5 attaches UTC.
    times = pd.date_range(pd.Timestamp(start).tz_localize(None), periods=n_hours, freq="h")
    lat = [22.0, 21.75]
    lon = [73.0, 73.25]
    shape = (n_hours, len(lat), len(lon))
    dims = ("valid_time", "latitude", "longitude")
    coords = {"valid_time": times, "latitude": lat, "longitude": lon}
    if expver:
        dims = ("expver",) + dims
        coords["expver"] = [1]

    def var(values: np.ndarray, units: str, long_name: str) -> xr.DataArray:
        arr = np.asarray(values, dtype="float32")
        if expver:
            arr = arr[np.newaxis, ...]
        return xr.DataArray(arr, dims=dims, coords=coords,
                            attrs={"units": units, "long_name": long_name})

    ds = xr.Dataset(
        {
            "2m_temperature": var(np.full(shape, 298.15), "K", "2 metre temperature"),
            "2m_dewpoint_temperature": var(np.full(shape, 288.15), "K", "2 metre dewpoint"),
            "10m_u_component_of_wind": var(np.full(shape, 3.0), "m s**-1", "10m u"),
            "10m_v_component_of_wind": var(np.full(shape, -4.0), "m s**-1", "10m v"),
            "100m_u_component_of_wind": var(np.full(shape, 6.0), "m s**-1", "100m u"),
            "100m_v_component_of_wind": var(np.full(shape, -8.0), "m s**-1", "100m v"),
            "total_precipitation": var(np.full(shape, 0.002), "m", "Total precipitation"),
            "surface_solar_radiation_downwards": var(
                np.full(shape, 180000.0), "J m**-2", "Surface solar radiation downwards"
            ),
            "total_cloud_cover": var(np.full(shape, 0.4), "(0 - 1)", "Total cloud cover"),
            "mean_sea_level_pressure": var(np.full(shape, 101325.0), "Pa", "MSL pressure"),
            "instantaneous_10m_wind_gust": var(np.full(shape, 10.0), "m s**-1", "Wind gust"),
        },
        attrs={"Conventions": "CF-1.7", "history": "ERA5"},
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    ds.to_netcdf(path)
    ds.close()
    return path


def make_sidecar(path: Path, meta: dict) -> None:
    Path(str(path) + ".meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")


GRIB_LEVEL_TYPES = {
    "2 m above ground": ("heightAboveGround", 2),
    "10 m above ground": ("heightAboveGround", 10),
    "100 m above ground": ("heightAboveGround", 100),
    "surface": ("surface", 0),
    "entire atmosphere": ("atmosphere", 0),
    "mean sea level": ("meanSea", 0),
}


def make_grib(short_name: str, *, level_type: str = "surface", level: int = 0,
              step: int = 1, statistic: int | None = None, step_range: str | None = None,
              value: float = 280.0) -> bytes:
    gid = eccodes.codes_grib_new_from_samples("regular_ll_sfc_grib2")
    try:
        eccodes.codes_set(gid, "Ni", 3)
        eccodes.codes_set(gid, "Nj", 3)
        eccodes.codes_set(gid, "latitudeOfFirstGridPointInDegrees", 22.0)
        eccodes.codes_set(gid, "latitudeOfLastGridPointInDegrees", 21.5)
        eccodes.codes_set(gid, "longitudeOfFirstGridPointInDegrees", 73.0)
        eccodes.codes_set(gid, "longitudeOfLastGridPointInDegrees", 73.5)
        lt, lv = GRIB_LEVEL_TYPES.get(level_type, ("surface", 0))
        eccodes.codes_set(gid, "typeOfLevel", lt)
        eccodes.codes_set(gid, "level", level)
        eccodes.codes_set(gid, "dataDate", 20260401)
        eccodes.codes_set(gid, "dataTime", 0)
        if statistic is not None:
            eccodes.codes_set(gid, "productDefinitionTemplateNumber", 8)
            eccodes.codes_set(gid, "typeOfStatisticalProcessing", statistic)
            eccodes.codes_set(gid, "forecastTime", 0)
            eccodes.codes_set(gid, "stepRange", step_range or f"0-{step}")
        else:
            eccodes.codes_set(gid, "step", step)
        if level == 100 and short_name in ("u", "v"):
            short_name = f"100{short_name}"
        eccodes.codes_set(gid, "shortName", short_name)
        # Match NOAA GFS GRIB2 parameter IDs so ecCodes units match real data.
        param_ids = {
            "2t": 167, "2d": 168, "2r": 260242,
            "10u": 165, "10v": 166, "100u": 131, "100v": 132,
            "gust": 260065, "tcc": 228164, "prmsl": 260074,
            "tp": 228228, "sdswrf": 235035,
        }
        if short_name in param_ids:
            eccodes.codes_set(gid, "paramId", param_ids[short_name])
        eccodes.codes_set_values(gid, np.full(9, value, dtype="float64"))
        return eccodes.codes_get_message(gid)
    finally:
        eccodes.codes_release(gid)


def make_gfs_grib(path: Path, *, step: int = 1, step_range: str | None = None,
                  include_accum: bool = True, tp_value: float = 6.0,
                  tcc_avg_duplicate: bool = False) -> Path:
    sr = step_range or f"0-{step}"
    parts = [
        make_grib("2t", level_type="2 m above ground", step=step, value=298.15),
        make_grib("2d", level_type="2 m above ground", step=step, value=288.15),
        make_grib("2r", level_type="2 m above ground", step=step, value=55.0),
        make_grib("10u", level_type="10 m above ground", step=step, value=3.0),
        make_grib("10v", level_type="10 m above ground", step=step, value=-4.0),
        make_grib("u", level_type="100 m above ground", level=100, step=step, value=6.0),
        make_grib("v", level_type="100 m above ground", level=100, step=step, value=-8.0),
        make_grib("gust", step=step, value=11.0),
        make_grib("tcc", level_type="entire atmosphere", step=step, value=40.0),
        make_grib("prmsl", level_type="mean sea level", step=step, value=101325.0),
    ]
    if include_accum:
        parts += [
            make_grib("tp", step=step, statistic=1, step_range=sr, value=tp_value),
            make_grib("sdswrf", step=step, statistic=0, step_range=sr, value=200.0),
        ]
    if tcc_avg_duplicate:
        parts.append(
            make_grib("tcc", level_type="entire atmosphere", step=step,
                      statistic=0, step_range=sr, value=99.0)
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"".join(parts))
    return path


# ---------------------------------------------------------------------------
# Readers
# ---------------------------------------------------------------------------


class TestReaders:
    def test_read_era5_coordinates_and_fields(self, tmp_path):
        path = make_era5_netcdf(tmp_path / "era5.nc", expver=True)
        bundle = read_era5(path)
        assert bundle.source == "ERA5"
        assert len(bundle.valid_times) == 3
        assert str(bundle.valid_times.tz) == "UTC"
        assert len(bundle.latitude) == 4  # 2x2 flattened
        assert set(bundle.fields) == {
            "t2m", "td2m", "u10", "v10", "u100", "v100",
            "precip", "radiation", "tcc", "msl", "gust",
        }
        assert bundle.fields["precip"].values.shape == (3, 4)
        assert bundle.fields["t2m"].units == "K"

    def test_read_era5_ambiguous_expver_raises(self, tmp_path):
        path = make_era5_netcdf(tmp_path / "era5.nc")
        ds = xr.open_dataset(path)
        ds = ds.assign_coords(expver=[1, 2])
        ds = xr.concat([ds, ds], dim="expver", data_vars="all")
        ds.to_netcdf(path)
        ds.close()
        with pytest.raises(ProcessingError, match="ambiguous expver"):
            read_era5(path)

    def test_read_gfs_variables_and_step_attributes(self, tmp_path):
        path = make_gfs_grib(tmp_path / "gfs.grib2", step=120, step_range="114-120", tp_value=12.0)
        bundle = read_gfs(path, run_time_utc="2026-04-01T00:00:00Z")
        assert bundle.source == "GFS"
        assert bundle.model == "gfs_0p25"
        assert bundle.lead_hours == 120.0
        assert str(bundle.valid_times[0]) == "2026-04-06 00:00:00+00:00"
        assert bundle.fields["precip"].step_range == "114-120"
        assert bundle.fields["precip"].step_type == "accum"
        assert bundle.fields["radiation"].step_type == "avg"
        assert bundle.fields["u100"].level == 100
        assert bundle.fields["tcc"].source_name == "tcc"


# ---------------------------------------------------------------------------
# ERA5 normalization
# ---------------------------------------------------------------------------


class TestNormalizeERA5:
    def test_all_transformations_and_metadata(self, tmp_path):
        path = make_era5_netcdf(tmp_path / "era5.nc")
        sidecar = {
            "version": "era5t",
            "sha256": "abc123",
            "acquisition_time_utc": "2026-12-01T12:00:00Z",
            "state": {"code": "MH"},
            "model": "era5_single_levels",
        }
        make_sidecar(path, sidecar)
        df = norm.normalize_era5(path)

        assert len(df) == 3 * 4
        assert list(df.columns) == list(norm.SILVER_COLUMNS)
        assert set(df["source"]) == {"ERA5"}
        assert set(df["product"]) == {"reanalysis"}
        assert set(df["version"]) == {"era5t"}
        assert set(df["state_code"]) == {"MH"}
        assert df["run_time_utc"].isna().all()
        assert df["lead_hours"].isna().all()
        assert df["ingested_at_utc"].iloc[0] == pd.Timestamp("2026-12-01T12:00:00Z")
        assert set(df["bronze_sha256"]) == {"abc123"}

        row = df.iloc[0]
        assert row["t2m_c"] == pytest.approx(25.0)
        assert row["td2m_c"] == pytest.approx(15.0)
        assert row["rh_pct"] == pytest.approx(53.8, abs=0.2)
        assert row["wind10m_ms"] == pytest.approx(5.0)
        assert row["wind10m_dir_deg"] == pytest.approx(323.13, abs=0.1)
        assert row["wind100m_ms"] == pytest.approx(10.0)
        assert row["gust_ms"] == pytest.approx(10.0)
        assert row["precip_mm_hr"] == pytest.approx(2.0)  # 0.002 m -> 2 mm/h
        assert row["ghi_wm2"] == pytest.approx(50.0)      # 180000 J/m^2 / 3600
        assert row["tcc_pct"] == pytest.approx(40.0)      # 0.4 fraction -> 40%
        assert row["msl_hpa"] == pytest.approx(1013.25)
        # Original source values and units retained
        assert row["raw_t2m"] == pytest.approx(298.15)
        assert row["raw_precip"] == pytest.approx(0.002)
        assert row["raw_radiation"] == pytest.approx(180000.0)
        assert row["raw_tcc"] == pytest.approx(0.4)
        assert '"t2m": "K"' in row["raw_units"]
        assert "era5_1h_accum" in row["qc_flags"]
        assert "preliminary" in row["qc_flags"]

        # First hour of each chunk is explicitly flagged, not silently trusted.
        first = df[df["valid_time_utc"] == pd.Timestamp("2026-04-01T00:00:00Z")]
        assert all("first_hour_of_chunk" in f for f in first["qc_flags"])
        later = df[df["valid_time_utc"] == pd.Timestamp("2026-04-01T01:00:00Z")]
        assert all("first_hour_of_chunk" not in f for f in later["qc_flags"])

    def test_cumulative_diff_mode_with_carry_over(self, tmp_path):
        path = make_era5_netcdf(tmp_path / "era5.nc", n_hours=2)
        df = norm.normalize_era5(path, accumulation_mode="cumulative_diff")
        first = df[df["valid_time_utc"] == pd.Timestamp("2026-04-01T00:00:00Z")]
        second = df[df["valid_time_utc"] == pd.Timestamp("2026-04-01T01:00:00Z")]
        assert first["precip_mm_hr"].isna().all()
        assert all("missing_accumulation_start" in f for f in first["qc_flags"])
        assert second["precip_mm_hr"].iloc[0] == pytest.approx(0.0)
        assert "differenced_accumulation" in second["qc_flags"].iloc[0]

        carry = {
            "precip": (pd.Timestamp("2026-03-31T23:00:00Z"), np.full(4, 0.001)),
            "radiation": (pd.Timestamp("2026-03-31T23:00:00Z"), np.full(4, 180000.0)),
        }
        df2 = norm.normalize_era5(path, accumulation_mode="cumulative_diff",
                                  previous_cumulative=carry)
        first2 = df2[df2["valid_time_utc"] == pd.Timestamp("2026-04-01T00:00:00Z")]
        assert first2["precip_mm_hr"].iloc[0] == pytest.approx(1.0)
        assert first2["ghi_wm2"].iloc[0] == pytest.approx(0.0)
        assert "missing_accumulation_start" not in first2["qc_flags"].iloc[0]

    def test_invalid_and_missing_values_flagged_not_interpolated(self, tmp_path):
        path = make_era5_netcdf(tmp_path / "era5.nc", n_hours=1)
        with xr.open_dataset(path) as ds:
            mod = ds.load()
        mod["2m_temperature"].values[0, 0, 0] = np.nan
        mod["2m_temperature"].values[0, 0, 1] = 400.0  # out of range (>60 C)
        mod["total_precipitation"].values[0, 0, 0] = -1.0
        mod.to_netcdf(path)
        mod.close()
        df = norm.normalize_era5(path)
        assert np.isnan(df["t2m_c"].iloc[0])
        assert "missing_t2m_c" in df["qc_flags"].iloc[0]
        assert np.isnan(df["t2m_c"].iloc[1])
        assert "out_of_range_t2m_c" in df["qc_flags"].iloc[1]
        assert np.isnan(df["precip_mm_hr"].iloc[0])
        assert "out_of_range_precip_mm_hr" in df["qc_flags"].iloc[0]
        # Neighbouring valid cells remain untouched (no interpolation).
        assert df["t2m_c"].iloc[2] == pytest.approx(25.0)


# ---------------------------------------------------------------------------
# GFS normalization
# ---------------------------------------------------------------------------


class TestNormalizeGFS:
    def test_hourly_period_accumulations_and_metadata(self, tmp_path):
        path = make_gfs_grib(tmp_path / "f001.grib2", step=1, tp_value=2.0)
        sidecar = {
            "initialization_time_utc": "2026-04-01T00:00:00Z",
            "ingestion_timestamp_utc": "2026-04-01T00:05:00Z",
            "model": "gfs_0p25",
            "sha256": "deadbeef",
            "state": {"code": "MH"},
            "version": "gfs_oper",
        }
        make_sidecar(path, sidecar)
        df = norm.normalize_gfs(path)

        assert len(df) == 9
        assert set(df["source"]) == {"GFS"}
        assert set(df["product"]) == {"forecast"}
        assert set(df["version"]) == {"gfs_oper"}
        assert set(df["state_code"]) == {"MH"}
        assert df["run_time_utc"].iloc[0] == pd.Timestamp("2026-04-01T00:00:00Z")
        assert df["valid_time_utc"].iloc[0] == pd.Timestamp("2026-04-01T01:00:00Z")
        assert df["lead_hours"].iloc[0] == 1.0
        assert df["ingested_at_utc"].iloc[0] == pd.Timestamp("2026-04-01T00:05:00Z")
        assert set(df["bronze_sha256"]) == {"deadbeef"}

        row = df.iloc[0]
        assert row["t2m_c"] == pytest.approx(25.0)
        assert row["rh_pct"] == pytest.approx(53.8, abs=0.2)
        assert row["wind10m_ms"] == pytest.approx(5.0)
        assert row["wind100m_ms"] == pytest.approx(10.0)
        assert row["gust_ms"] == pytest.approx(11.0)
        assert row["precip_mm_hr"] == pytest.approx(2.0)
        assert row["ghi_wm2"] == pytest.approx(200.0)
        assert row["tcc_pct"] == pytest.approx(40.0)
        assert row["msl_hpa"] == pytest.approx(1013.25)
        assert row["raw_r2_direct"] == pytest.approx(55.0)
        assert row["precip_accum_hours"] == 1.0
        assert row["radiation_accum_hours"] == 1.0

    def test_six_hour_period_accumulation_divided_by_six(self, tmp_path):
        path = make_gfs_grib(tmp_path / "f120.grib2", step=120, step_range="114-120", tp_value=12.0)
        df = norm.normalize_gfs(path, run_time_utc="2026-04-01T00:00:00Z")
        row = df.iloc[0]
        assert row["lead_hours"] == 120.0
        assert row["valid_time_utc"] == pd.Timestamp("2026-04-06T00:00:00Z")
        assert row["precip_mm_hr"] == pytest.approx(2.0)  # 12 mm over 6 hours
        assert row["precip_accum_hours"] == 6.0
        assert row["ghi_wm2"] == pytest.approx(200.0)     # already averaged W/m^2
        assert row["radiation_accum_hours"] == 6.0
        assert "precip_period_6h" in row["qc_flags"]
        assert "radiation_period_6h" in row["qc_flags"]

    def test_missing_accum_fields_flagged_not_zero_filled(self, tmp_path):
        path = make_gfs_grib(tmp_path / "f000.grib2", step=0, include_accum=False)
        df = norm.normalize_gfs(path, run_time_utc="2026-04-01T00:00:00Z")
        assert df["precip_mm_hr"].isna().all()
        assert df["ghi_wm2"].isna().all()
        assert all("missing_precip_field" in f for f in df["qc_flags"])
        assert all("missing_radiation_field" in f for f in df["qc_flags"])

    def test_duplicate_tcdc_instant_preferred(self, tmp_path):
        path = make_gfs_grib(tmp_path / "dup.grib2", step=1, tcc_avg_duplicate=True)
        df = norm.normalize_gfs(path, run_time_utc="2026-04-01T00:00:00Z")
        assert df["tcc_pct"].iloc[0] == pytest.approx(40.0)
        notes = read_gfs(path, run_time_utc="2026-04-01T00:00:00Z").duplicate_notes
        assert any("tcc" in note and "instant" in note for note in notes)

    def test_invalid_grib_semantics_raise(self, tmp_path):
        path = make_gfs_grib(tmp_path / "bad.grib2", step=120, step_range="0-120", tp_value=600.0)
        # A cumulative-since-run field cannot be treated as an hourly value;
        # with one step and no carry-over, its rate must be NaN and flagged.
        df = norm.normalize_gfs(path, run_time_utc="2026-04-01T00:00:00Z")
        assert df["precip_mm_hr"].isna().all()
        assert all("missing_accumulation_start" in f for f in df["qc_flags"])


# ---------------------------------------------------------------------------
# Silver Parquet builder
# ---------------------------------------------------------------------------


class TestBuildSilver:
    def _bronze_tree(self, tmp_path: Path) -> Path:
        raw = tmp_path / "raw"
        era5 = raw / "era5" / "date=2026-04-01" / "bbox=MH" / "version=era5_final" / "request=abc.nc"
        make_era5_netcdf(era5, n_hours=2)
        make_sidecar(era5, {
            "version": "era5_final", "sha256": "e1", "state": {"code": "MH"},
            "acquisition_time_utc": "2026-12-01T00:00:00Z",
            "window": {"start_utc": "2026-04-01T00:00:00Z"},
        })
        gfs = raw / "gfs" / "run=2026040100" / "f001" / "state=MH" / "gfs_MH_f001.grib2"
        make_gfs_grib(gfs, step=1, tp_value=1.0)
        make_sidecar(gfs, {
            "version": "gfs_oper", "sha256": "g1", "model": "gfs_0p25",
            "state": {"code": "MH"}, "initialization_time_utc": "2026-04-01T00:00:00Z",
            "ingestion_timestamp_utc": "2026-04-01T00:05:00Z",
        })
        return raw

    def test_discover_and_build_parquet_idempotently(self, tmp_path):
        raw = self._bronze_tree(tmp_path)
        processed = tmp_path / "processed"
        assert len(discover_bronze(raw)) == 2

        summary = build_silver(raw, processed)
        assert summary["written"] == 2 and summary["skipped"] == 0
        assert summary["errors"] == []
        assert summary["rows_written"] == 2 * 4 + 9

        parquets = sorted(processed.rglob("*.parquet"))
        assert len(parquets) == 2
        for pq in parquets:
            assert Path(str(pq) + ".meta.json").is_file()
            df = pd.read_parquet(pq)
            assert str(df["valid_time_utc"].dt.tz) == "UTC"
            assert "qc_flags" in df.columns and "raw_t2m" in df.columns
            assert "t2m_c" in df.columns and "run_time_utc" in df.columns

        # Re-run is idempotent: nothing rewritten.
        again = build_silver(raw, processed)
        assert again["written"] == 0 and again["skipped"] == 2

    def test_filter_by_source_and_state(self, tmp_path):
        raw = self._bronze_tree(tmp_path)
        processed = tmp_path / "processed"
        summary = build_silver(raw, processed, source="GFS", state="MH")
        assert summary["discovered"] == 1 and summary["written"] == 1
        assert len(list(processed.rglob("*.parquet"))) == 1
        assert build_silver(raw, processed, state="GA")["discovered"] == 0

    def test_dry_run_writes_nothing(self, tmp_path):
        raw = self._bronze_tree(tmp_path)
        processed = tmp_path / "processed"
        summary = build_silver(raw, processed, dry_run=True)
        assert summary["discovered"] == 2 and summary["written"] == 0
        assert not processed.exists()

    def test_era5_cumulative_diff_carry_over_across_chunks(self, tmp_path):
        """Adjacent ERA5 cumulative chunks difference using the previous chunk's last value."""
        raw = tmp_path / "raw"
        first = raw / "era5" / "date=2026-04-01" / "bbox=MH" / "version=era5_final" / "chunk1.nc"
        second = raw / "era5" / "date=2026-04-02" / "bbox=MH" / "version=era5_final" / "chunk2.nc"
        make_era5_netcdf(first, n_hours=2, start="2026-04-01T00:00:00Z")
        make_era5_netcdf(second, n_hours=2, start="2026-04-01T02:00:00Z")
        for path, sha, start in ((first, "e1", "2026-04-01T00:00:00Z"),
                                 (second, "e2", "2026-04-01T02:00:00Z")):
            make_sidecar(path, {
                "version": "era5_final", "sha256": sha, "state": {"code": "MH"},
                "window": {"start_utc": start},
            })
        processed = tmp_path / "processed"
        summary = build_silver(raw, processed, accumulation_mode="cumulative_diff")
        assert summary["written"] == 2 and summary["errors"] == []
        p1 = processed / "silver" / "source=ERA5" / "product=reanalysis" / "state_code=MH" / "version=era5_final" / "chunk1__cumulative_diff.parquet"
        p2 = p1.with_name("chunk2__cumulative_diff.parquet")
        df1 = pd.read_parquet(p1)
        df2 = pd.read_parquet(p2)
        first1 = df1[df1["valid_time_utc"] == pd.Timestamp("2026-04-01T00:00:00Z")]
        second1 = df1[df1["valid_time_utc"] == pd.Timestamp("2026-04-01T01:00:00Z")]
        assert first1["precip_mm_hr"].isna().all()  # no carry before first chunk
        np.testing.assert_allclose(second1["precip_mm_hr"], 0.0)
        # First hour of chunk2 is differenced against chunk1's last raw value 0.002 m.
        first2 = df2[df2["valid_time_utc"] == pd.Timestamp("2026-04-01T02:00:00Z")]
        np.testing.assert_allclose(first2["precip_mm_hr"], 0.0)
        assert all("missing_accumulation_start" not in f for f in first2["qc_flags"])
        assert all("differenced_accumulation" in f for f in first2["qc_flags"])
        np.testing.assert_allclose(first2["ghi_wm2"], 0.0)

    def test_parquet_round_trip_all_columns(self, tmp_path):
        raw = self._bronze_tree(tmp_path)
        processed = tmp_path / "processed"
        build_silver(raw, processed, source="GFS")
        path = next(processed.rglob("*.parquet"))
        df = pd.read_parquet(path)
        assert list(df.columns) == list(norm.SILVER_COLUMNS)
        assert str(df["valid_time_utc"].dt.tz) == "UTC"
        assert str(df["run_time_utc"].dt.tz) == "UTC"
        assert str(df["ingested_at_utc"].dt.tz) == "UTC"
        assert df["raw_t2m"].iloc[0] == pytest.approx(298.15)
        assert isinstance(df["qc_flags"].iloc[0], np.ndarray)

    def test_missing_sidecar_strict_raises(self, tmp_path):
        raw = self._bronze_tree(tmp_path)
        orphan = raw / "era5" / "date=2026-04-02" / "bbox=MH" / "version=era5_final" / "orphan.nc"
        make_era5_netcdf(orphan, n_hours=1)
        assert len(discover_bronze(raw)) == 2  # orphan without sidecar ignored
        with pytest.raises(ProcessingError):
            build_silver(raw, tmp_path / "processed", strict=True)
