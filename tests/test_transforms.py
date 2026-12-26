"""Unit tests for pure Silver-layer weather transformations."""

from __future__ import annotations

import numpy as np
import pytest

from india_weather.processing import transforms as tr
from india_weather.utils.exceptions import ProcessingError


class TestTemperature:
    def test_kelvin_to_celsius(self):
        np.testing.assert_allclose(
            tr.kelvin_to_celsius([273.15, 300.0, np.nan]),
            [0.0, 26.85, np.nan], equal_nan=True,
        )

    def test_celsius_passthrough(self):
        np.testing.assert_allclose(tr.kelvin_to_celsius([10.0, -5.0], units="C"), [10.0, -5.0])

    def test_invalid_unit_raises(self):
        with pytest.raises(ProcessingError, match="Unsupported temperature units"):
            tr.kelvin_to_celsius([280.0], units="F")

    def test_infinities_become_nan_with_flag(self):
        flags = [set(), set(), set()]
        out = tr.sanitize_values(
            [np.inf, -np.inf, 1.0], flags=flags,
            invalid_flag="bad_temp", missing_flag="missing_temp",
        )
        assert np.isnan(out[0]) and np.isnan(out[1]) and out[2] == 1.0
        assert flags == [{"bad_temp", "missing_temp"}, {"bad_temp", "missing_temp"}, set()]
        np.testing.assert_allclose(
            tr.kelvin_to_celsius([np.inf, 273.15]), [np.nan, 0.0], equal_nan=True
        )

    def test_short_flags_list_raises(self):
        with pytest.raises(ProcessingError, match="flags list"):
            tr.sanitize_values([1.0, 2.0], flags=[set()])


class TestWind:
    def test_wind_speed(self):
        np.testing.assert_allclose(tr.compute_wind_speed([3.0, 0.0, np.nan], [4.0, 0.0, 1.0]),
                                   [5.0, 0.0, np.nan], equal_nan=True)

    def test_wind_speed_broadcast(self):
        np.testing.assert_allclose(tr.compute_wind_speed(3.0, np.array([4.0, 0.0])), [5.0, 3.0])

    def test_wind_speed_shape_mismatch(self):
        with pytest.raises(ProcessingError, match="Incompatible wind component shapes"):
            tr.compute_wind_speed([1, 2], [1, 2, 3])

    def test_wind_direction_meteorological(self):
        # u=0, v=-1 -> wind blowing toward south => from north (0 deg)
        # u=1, v=0 -> toward east => from west (270 deg)
        # u=-1, v=0 -> toward west => from east (90 deg)
        np.testing.assert_allclose(
            tr.compute_wind_direction([0.0, 1.0, -1.0, 0.0], [-1.0, 0.0, 0.0, 0.0]),
            [0.0, 270.0, 90.0, np.nan], equal_nan=True,
        )


class TestRelativeHumidity:
    def test_magnus_reference_value(self):
        # T=20 C, Td=10 C -> RH ~ 52.5%
        rh = tr.magnus_rh(20.0, 10.0)
        assert float(rh) == pytest.approx(52.5, abs=0.2)

    def test_saturated_and_missing(self):
        rh = tr.magnus_rh([20.0, 20.0, np.nan], [20.0, np.nan, 10.0])
        assert float(rh[0]) == pytest.approx(100.0, abs=0.01)
        assert np.isnan(rh[1]) and np.isnan(rh[2])

    def test_small_supersaturation_clamped_with_flag(self):
        flags = [set(), set()]
        rh = tr.magnus_rh([10.0, 10.0], [10.3, 20.0], flags=flags)
        assert float(rh[0]) == 100.0
        assert "clamped_rh_pct" in flags[0]
        assert np.isnan(rh[1])
        assert "supersaturated_rh" in flags[1]

    def test_missing_input_flag(self):
        flags = [set()]
        tr.magnus_rh(np.nan, 10.0, flags=flags)
        assert "missing_rh_inputs" in flags[0]


class TestCloudCoverAndPressure:
    def test_cloud_cover_fraction_to_percent(self):
        np.testing.assert_allclose(
            tr.normalize_cloud_cover([0.0, 0.25, 1.0, np.nan], units="(0 - 1)"),
            [0.0, 25.0, 100.0, np.nan], equal_nan=True,
        )
        np.testing.assert_allclose(tr.normalize_cloud_cover([0.0, 45.0], units="%"), [0.0, 45.0])
        np.testing.assert_allclose(tr.normalize_cloud_cover([0.3], fraction=True), [30.0])
        np.testing.assert_allclose(tr.normalize_cloud_cover([0.3], units=""), [0.3])

    def test_pressure_pa_to_hpa(self):
        np.testing.assert_allclose(tr.normalize_pressure([101325.0], units="Pa"), [1013.25])
        np.testing.assert_allclose(tr.normalize_pressure([1013.25], units="hPa"), [1013.25])
        with pytest.raises(ProcessingError, match="Unsupported pressure units"):
            tr.normalize_pressure([1.0], units="psi")


class TestStepRange:
    def test_parse_step_range(self):
        assert tr.parse_step_range("0-1") == (0.0, 1.0, "hour")
        assert tr.parse_step_range("114-120") == (114.0, 6.0, "hour")
        assert tr.parse_step_range("0-1 hour") == (0.0, 1.0, "hour")
        assert tr.parse_step_range("0-5 day") == (0.0, 120.0, "day")
        assert tr.parse_step_range("120") == (0.0, 120.0, "hour")

    @pytest.mark.parametrize("text", ["", "garbage", "5-5", "10-3", "1-2 week"])
    def test_invalid_step_range(self, text):
        with pytest.raises(ProcessingError):
            tr.parse_step_range(text)


class TestAccumulationClassification:
    def test_era5_hourly_totals_default(self):
        p = tr.classify_accumulation(source="ERA5", units="m", field_kind="precip")
        r = tr.classify_accumulation(source="ERA5", units="J m**-2", field_kind="radiation")
        assert (p.kind, p.period_hours) == ("period_accum", 1.0)
        assert (r.kind, r.period_hours) == ("period_accum", 1.0)

    def test_era5_cumulative_diff_mode(self):
        p = tr.classify_accumulation(
            source="ERA5", units="m", field_kind="precip", era5_mode="cumulative_diff"
        )
        assert p.kind == "cumulative_accum"

    def test_era5_unknown_units_raise(self):
        with pytest.raises(ProcessingError, match="Unsupported ERA5 precipitation units"):
            tr.classify_accumulation(source="ERA5", units="mm/day", field_kind="precip")

    def test_gfs_period_accum(self):
        spec = tr.classify_accumulation(
            source="GFS", step_range="114-120", step_type="accum",
            units="kg m**-2", field_kind="precip",
        )
        assert (spec.kind, spec.period_hours, spec.start_hour) == ("period_accum", 6.0, 114.0)

    def test_gfs_cumulative_since_run(self):
        spec = tr.classify_accumulation(
            source="GFS", step_range="0-5 day", step_type="accum",
            units="kg m**-2", field_kind="precip",
        )
        assert (spec.kind, spec.period_hours) == ("cumulative_accum", 120.0)

    def test_gfs_avg_flux_and_avg_energy(self):
        flux = tr.classify_accumulation(
            source="GFS", step_range="0-6", step_type="avg",
            units="W m**-2", field_kind="radiation",
        )
        energy = tr.classify_accumulation(
            source="GFS", step_range="0-6", step_type="avg",
            units="J m**-2", field_kind="radiation",
        )
        assert (flux.kind, flux.period_hours) == ("avg_flux", 6.0)
        assert (energy.kind, energy.period_hours) == ("avg_energy", 6.0)

    def test_gfs_unknown_semantics_raise(self):
        with pytest.raises(ProcessingError, match="Unsupported GFS precip semantics"):
            tr.classify_accumulation(
                source="GFS", step_range="0-10 day", step_type="instant",
                units="kg m**-2", field_kind="precip",
            )


class TestPrecipitation:
    def test_precipitation_scale(self):
        assert tr.precipitation_scale_to_mm("m") == 1000.0
        assert tr.precipitation_scale_to_mm("kg m**-2") == 1.0
        assert tr.precipitation_scale_to_mm("mm") == 1.0
        with pytest.raises(ProcessingError, match="Unsupported precipitation units"):
            tr.precipitation_scale_to_mm("inch")

    def test_period_accum_to_hourly_rate(self):
        flags = [set(), set(), set()]
        out = tr.period_accum_to_hourly_rate(
            [12.0, np.nan, np.inf], period_hours=6.0, flags=flags,
            missing_flag="missing_raw_precip",
        )
        np.testing.assert_allclose(out, [2.0, np.nan, np.nan], equal_nan=True)
        assert "missing_raw_precip" in flags[1]
        assert "invalid_raw_precip" in flags[2]

    def test_period_accum_invalid_hours(self):
        with pytest.raises(ProcessingError, match="Invalid period_hours"):
            tr.period_accum_to_hourly_rate([1.0], period_hours=0.0)

    def test_cumulative_diff_basic(self):
        times = ["2026-04-01T00:00:00Z", "2026-04-01T01:00:00Z", "2026-04-01T02:00:00Z"]
        flags = [set() for _ in range(3)]
        out = tr.cumulative_diff_to_hourly_rate([0.0, 0.002, 0.005], times, scale=1000.0, flags=flags)
        np.testing.assert_allclose(out, [np.nan, 2.0, 3.0], equal_nan=True)
        assert "missing_accumulation_start" in flags[0]
        assert "differenced_accumulation" in flags[1]

    def test_cumulative_diff_with_carry_over(self):
        times = ["2026-04-01T00:00:00Z"]
        flags = [set()]
        out = tr.cumulative_diff_to_hourly_rate(
            [0.003], times, scale=1000.0,
            previous_value=0.001, previous_time="2026-03-31T23:00:00Z", flags=flags,
        )
        np.testing.assert_allclose(out, [2.0])
        assert "differenced_accumulation" in flags[0]
        assert "missing_accumulation_start" not in flags[0]

    def test_cumulative_diff_negative_and_non_hourly(self):
        times = ["2026-04-01T00:00:00Z", "2026-04-01T01:00:00Z", "2026-04-01T03:00:00Z"]
        flags = [set() for _ in range(3)]
        out = tr.cumulative_diff_to_hourly_rate(
            [1.0, 0.5, 0.6], times, scale=1.0,
            previous_value=0.2, previous_time="2026-03-31T23:00:00Z", flags=flags,
        )
        assert np.isnan(out[1]) and "negative_accumulation" in flags[1]
        assert out[2] == pytest.approx(0.05)
        assert "non_hourly_interval_2h" in flags[2]


class TestRadiation:
    def test_avg_flux_passthrough(self):
        spec = tr.AccumulationSpec("avg_flux", 6.0, "114-120", 114.0)
        flags = [set()]
        np.testing.assert_allclose(
            tr.radiation_to_wm2([250.0], ["2026-04-01T00:00:00Z"], spec=spec,
                                units="W m**-2", flags=flags),
            [250.0],
        )

    def test_era5_hourly_energy_to_wm2(self):
        spec = tr.classify_accumulation(source="ERA5", units="J m**-2", field_kind="radiation")
        out = tr.radiation_to_wm2(
            [360000.0 * 0.5, -100.0],
            ["2026-04-01T00:00:00Z", "2026-04-01T01:00:00Z"],
            spec=spec, units="J m**-2", flags=[set(), set()],
        )
        assert float(out[0]) == pytest.approx(50.0)
        assert np.isnan(out[1])

    def test_gfs_period_energy_to_wm2(self):
        spec = tr.AccumulationSpec("avg_energy", 6.0, "114-120", 114.0)
        out = tr.radiation_to_wm2(
            [3600.0 * 6 * 100.0], ["2026-04-01T00:00:00Z"], spec=spec, units="J m**-2"
        )
        assert float(out[0]) == pytest.approx(100.0)

    def test_cumulative_radiation_diff(self):
        spec = tr.AccumulationSpec("cumulative_accum", 1.0)
        out = tr.radiation_to_wm2(
            [360000.0, 720000.0],
            ["2026-04-01T00:00:00Z", "2026-04-01T01:00:00Z"],
            spec=spec, units="J m**-2",
            previous_value=0.0, previous_time="2026-03-31T23:00:00Z",
        )
        np.testing.assert_allclose(out, [100.0, 100.0])


class TestQualityControl:
    def test_range_bounds_and_flags(self):
        flags = [set(), set(), set()]
        out = tr.apply_quality_control(
            [25.0, 999.0, np.inf], "t2m_c", flags,
        )
        assert out[0] == 25.0 and np.isnan(out[1]) and np.isnan(out[2])
        assert "out_of_range_t2m_c" in flags[1]
        assert "invalid_t2m_c" in flags[2]

    def test_combine_flags_sorted(self):
        assert tr.combine_flags([{"b", "a"}, set()]) == [["a", "b"], []]
