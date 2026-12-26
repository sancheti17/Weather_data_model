"""Pure, unit-testable transformations for the Silver weather layer.

All functions operate on NumPy arrays (or array-like values) with ``NaN``
representing missing data. They never interpolate, fill gaps, or silently
guess accumulation intervals: when an interval or unit cannot be determined,
a :class:`ProcessingError` is raised or the affected values are returned as
``NaN`` with an explicit quality flag.

Accumulation semantics (critical):
    - ERA5 ``total_precipitation`` (m) and ``surface_solar_radiation_downwards``
      (J m**-2) are accumulated over the interval since the previous
      post-processing step (normally 1 hour). Consecutive values must be
      **differenced**; the first value of a standalone chunk has no defined
      interval unless a previous cumulative value is supplied.
    - GFS ``APCP`` / ``tp`` in the Bronze layer is a **period accumulation**
      (``stepRange`` such as ``0-1`` or ``114-120`` hours): divide by the
      number of hours in ``stepRange`` to get mm/hour. A cumulative-since-run
      field (``0-5 day``, ``0-10 day``) must be **differenced** between
      consecutive leads instead.
    - GFS ``DSWRF`` / ``sdswrf`` is already a time-averaged flux in W m**-2
      (pdt 8, ``avg``): pass through unchanged. Only J m**-2 accumulations
      are differenced and divided by the interval in seconds.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Any, Iterable, Mapping

import numpy as np
import pandas as pd

from india_weather.utils.exceptions import ProcessingError

KELVIN_OFFSET = 273.15
MAGNUS_A = 17.625
MAGNUS_B = 243.04

# Physical sanity ranges for canonical fields (DESIGN.md section 9).
VALID_RANGES: dict[str, tuple[float, float]] = {
    "t2m_c": (-60.0, 60.0),
    "td2m_c": (-80.0, 40.0),
    "rh_pct": (0.0, 100.0),
    "wind10m_ms": (0.0, 80.0),
    "wind10m_dir_deg": (0.0, 360.0),
    "wind100m_ms": (0.0, 100.0),
    "gust_ms": (0.0, 120.0),
    "precip_mm_hr": (0.0, 500.0),
    "ghi_wm2": (0.0, 1500.0),
    "tcc_pct": (0.0, 100.0),
    "msl_hpa": (870.0, 1085.0),
}

_PERIOD_RE = re.compile(r"^(\d+)-(\d+)\s*(hour|day|h|d)?$", re.IGNORECASE)
_SINGLE_RE = re.compile(r"^(\d+)\s*(hour|day|h|d)?$", re.IGNORECASE)
_UNIT_FACTORS = {
    "m": 1000.0,             # ERA5 total_precipitation (m of water equivalent)
    "metre": 1000.0,
    "meter": 1000.0,
    "mm": 1.0,
    "millimetre": 1.0,
    "millimeter": 1.0,
    "kg m**-2": 1.0,         # GFS APCP (kg/m^2 == mm)
    "kg/m^2": 1.0,
    "kg m-2": 1.0,
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _as_float_array(values: Any) -> np.ndarray:
    arr = np.asarray(values, dtype="float64")
    return arr


def _finite_mask(arr: np.ndarray) -> np.ndarray:
    return np.isfinite(arr)


def _normalise_unit(text: Any) -> str:
    return " ".join(str(text or "").strip().lower().replace("³", "3").split())


def sanitize_values(
    values: Any,
    *,
    name: str = "value",
    flags: list[set[str]] | None = None,
    invalid_flag: str | None = None,
    missing_flag: str | None = None,
) -> np.ndarray:
    """Convert to float64 and replace infinities with NaN, recording flags."""
    arr = _as_float_array(values)
    if flags is not None and len(flags) < arr.size:
        raise ProcessingError(
            f"flags list ({len(flags)}) shorter than {name} values ({arr.size})"
        )
    bad = np.isinf(arr)
    if np.any(bad):
        arr = np.where(bad, np.nan, arr)
        if flags is not None and invalid_flag:
            for idx in np.flatnonzero(bad.reshape(-1)):
                flags[idx].add(invalid_flag)
    if flags is not None and missing_flag:
        for idx in np.flatnonzero(np.isnan(arr).reshape(-1)):
            flags[idx].add(missing_flag)
    return arr


# ---------------------------------------------------------------------------
# Scalar / vector transformations
# ---------------------------------------------------------------------------


def kelvin_to_celsius(values: Any, *, units: str | None = "K") -> np.ndarray:
    """Convert temperature to degrees Celsius. Refuses unknown units."""
    arr = sanitize_values(values, name="temperature")
    unit = _normalise_unit(units)
    if unit in ("", "k", "kelvin"):
        return arr - KELVIN_OFFSET
    if unit in ("c", "degc", "degree_celsius", "degrees_celsius", "celsius"):
        return arr
    raise ProcessingError(f"Unsupported temperature units: {units!r}")


def compute_wind_speed(u: Any, v: Any) -> np.ndarray:
    """Wind speed (m/s) from U and V components (broadcastable)."""
    u_arr = sanitize_values(u, name="u")
    v_arr = sanitize_values(v, name="v")
    try:
        u_b, v_b = np.broadcast_arrays(u_arr, v_arr)
    except ValueError as exc:
        raise ProcessingError(f"Incompatible wind component shapes: {u_arr.shape}, {v_arr.shape}") from exc
    return np.hypot(u_b, v_b)


def compute_wind_direction(u: Any, v: Any) -> np.ndarray:
    """Meteorological wind direction in degrees (0=north, 90=east).

    ``(270 - degrees(atan2(v, u))) % 360``; calm/zero-wind cells return NaN
    rather than an arbitrary direction.
    """
    speed = compute_wind_speed(u, v)
    u_arr, v_arr = np.broadcast_arrays(sanitize_values(u), sanitize_values(v))
    with np.errstate(invalid="ignore", divide="ignore"):
        direction = (270.0 - np.degrees(np.arctan2(v_arr, u_arr))) % 360.0
    return np.where((speed > 0) & np.isfinite(speed), direction, np.nan)


def magnus_rh(
    temperature_c: Any,
    dewpoint_c: Any,
    *,
    clamp_small_excess: float = 5.0,
    flags: list[set[str]] | None = None,
) -> np.ndarray:
    """Relative humidity (%) from temperature and dewpoint using Magnus.

    ``RH = 100 * exp((17.625 * Td / (243.04 + Td)) - (17.625 * T / (243.04 + T)))``

    Supersaturation up to ``100 + clamp_small_excess`` is clamped to 100%
    (flagged ``clamped_rh_pct``); larger excess is invalid, flagged
    ``supersaturated_rh`` and returned as NaN. Missing inputs return NaN with
    ``missing_rh_inputs`` (never interpolated).
    """
    t_arr = sanitize_values(temperature_c, name="temperature_c")
    td_arr = sanitize_values(dewpoint_c, name="dewpoint_c")
    try:
        t_b, td_b = np.broadcast_arrays(t_arr, td_arr)
    except ValueError as exc:
        raise ProcessingError(
            f"Incompatible temperature/dewpoint shapes: {t_arr.shape}, {td_arr.shape}"
        ) from exc
    if flags is not None and len(flags) < t_b.size:
        raise ProcessingError("flags list shorter than values")
    with np.errstate(invalid="ignore", divide="ignore", over="ignore"):
        sat_vp_t = np.exp((MAGNUS_A * t_b) / (MAGNUS_B + t_b))
        sat_vp_td = np.exp((MAGNUS_A * td_b) / (MAGNUS_B + td_b))
        rh = 100.0 * (sat_vp_td / sat_vp_t)
    rh = np.where(np.isfinite(rh), rh, np.nan)
    bad_excess = rh > (100.0 + clamp_small_excess)
    clamped = (rh > 100.0) & (~bad_excess) & np.isfinite(rh)
    missing = ~np.isfinite(t_b) | ~np.isfinite(td_b)
    rh = np.where(clamped, 100.0, rh)
    rh = np.where(bad_excess, np.nan, rh)
    rh = np.where(rh < 0.0, np.nan, rh)
    if flags is not None:
        flat = rh.reshape(-1)
        for idx in np.flatnonzero(missing.reshape(-1)):
            flags[idx].add("missing_rh_inputs")
        for idx in np.flatnonzero(clamped.reshape(-1)):
            flags[idx].add("clamped_rh_pct")
        for idx in np.flatnonzero(bad_excess.reshape(-1)):
            flags[idx].add("supersaturated_rh")
    return rh


def normalize_cloud_cover(values: Any, *, units: str | None = None, fraction: bool | None = None) -> np.ndarray:
    """Normalize total cloud cover to percent (0-100)."""
    arr = sanitize_values(values, name="cloud_cover")
    unit = _normalise_unit(units)
    is_fraction = fraction if fraction is not None else (
        "0 - 1" in unit or "0-1" in unit or unit in ("1", "fraction")
    )
    return arr * 100.0 if is_fraction else arr


def normalize_pressure(values: Any, *, units: str | None = "Pa") -> np.ndarray:
    """Convert mean sea level pressure to hPa."""
    arr = sanitize_values(values, name="pressure")
    unit = _normalise_unit(units)
    if unit in ("", "pa", "pascal", "n m**-2"):
        return arr / 100.0
    if unit in ("hpa", "hectopascal", "mb", "millibar"):
        return arr
    raise ProcessingError(f"Unsupported pressure units: {units!r}")


# ---------------------------------------------------------------------------
# Accumulation interval detection and conversion
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AccumulationSpec:
    """Interval semantics of one accumulated or averaged raw field."""

    kind: str                    # period_accum | cumulative_accum | avg_flux | avg_energy | instant
    period_hours: float | None = None
    step_range: str = ""
    start_hour: float | None = None


def parse_step_range(step_range: str | None) -> tuple[float | None, float | None, str]:
    """Parse a GRIB ``stepRange`` such as ``0-1``, ``114-120``, ``0-5 day``.

    Returns ``(start_hour, duration_hours, unit)``; raises
    :class:`ProcessingError` for unparseable values.
    """
    text = str(step_range or "").strip()
    if not text:
        raise ProcessingError("Empty stepRange: cannot determine accumulation interval")
    match = _PERIOD_RE.match(text)
    if match:
        start, end, unit = int(match.group(1)), int(match.group(2)), match.group(3) or "hour"
        if end <= start:
            raise ProcessingError(f"Invalid stepRange {text!r}: end <= start")
        factor = 24.0 if unit.lower().startswith("d") else 1.0
        return float(start) * factor, float(end - start) * factor, unit
    match = _SINGLE_RE.match(text)
    if match:
        end, unit = int(match.group(1)), match.group(2) or "hour"
        factor = 24.0 if unit.lower().startswith("d") else 1.0
        return 0.0, float(end) * factor, unit
    raise ProcessingError(f"Unrecognised stepRange {text!r}: cannot determine accumulation interval")


def classify_accumulation(
    *,
    source: str,
    step_range: str | None = None,
    step_type: str | None = None,
    units: str | None = None,
    field_kind: str = "precip",
    era5_mode: str = "hourly_totals",
) -> AccumulationSpec:
    """Determine how an accumulated/averaged field must be converted.

    ``source`` is ``"ERA5"`` or ``"GFS"``; ``field_kind`` is ``"precip"`` or
    ``"radiation"``. For ERA5 hourly single levels, the documented
    accumulation interval is **1 hour ending at the valid time**
    (``era5_mode="hourly_totals"``): scale precipitation to mm and divide the
    J m**-2 radiation total by 3600, without differencing. If a dataset is
    instead cumulative across the whole period, set
    ``era5_mode="cumulative_diff"`` to difference consecutive timestamps.
    For GFS, GRIB ``stepType`` and ``stepRange`` determine the interval.
    """
    src = str(source).upper()
    stype = str(step_type or "").lower()
    unit = _normalise_unit(units)

    if src == "ERA5":
        if era5_mode not in ("hourly_totals", "cumulative_diff"):
            raise ProcessingError(f"Unsupported era5_mode={era5_mode!r}")
        if field_kind == "precip" and unit not in ("m", "metre", "meter", "kg m**-2", "mm"):
            raise ProcessingError(f"Unsupported ERA5 precipitation units: {units!r}")
        if field_kind == "radiation" and unit not in ("j m**-2", "j/m**2", "j m-2", "w m**-2", "w/m**2"):
            raise ProcessingError(f"Unsupported ERA5 radiation units: {units!r}")
        if field_kind == "radiation" and unit in ("w m**-2", "w/m**2"):
            return AccumulationSpec("avg_flux", 1.0, "", 0.0)
        if era5_mode == "cumulative_diff":
            return AccumulationSpec("cumulative_accum", 1.0, "", 0.0)
        # ERA5 hourly single-level accumulations: 1-hour period, e.g. '0-1'.
        return AccumulationSpec("period_accum", 1.0, "0-1", 0.0)

    if src == "GFS":
        period_hours: float | None = None
        start_hour: float | None = None
        if step_range:
            start_hour, period_hours, _ = parse_step_range(step_range)
        if stype == "avg" or "avg" in str(step_range or ""):
            if unit in ("w m**-2", "w/m**2", "wm-2"):
                return AccumulationSpec("avg_flux", period_hours, str(step_range or ""), start_hour)
            if unit in ("j m**-2", "j/m**2", "j m-2"):
                if period_hours is None:
                    raise ProcessingError(f"Cannot average {field_kind} without stepRange")
                return AccumulationSpec("avg_energy", period_hours, str(step_range or ""), start_hour)
            raise ProcessingError(f"Unsupported GFS averaged {field_kind} units: {units!r}")
        if stype == "accum" or "acc" in str(step_range or ""):
            if period_hours is None or period_hours <= 0:
                raise ProcessingError(f"Cannot determine GFS accumulation interval from {step_range!r}")
            # A field starting at lead 0 and spanning many hours is cumulative
            # since run start (e.g. '0-5 day acc fcst'), NOT a 1-hour value.
            if start_hour is not None and start_hour == 0.0 and period_hours > 1.0:
                return AccumulationSpec(
                    "cumulative_accum", period_hours, str(step_range or ""), start_hour
                )
            return AccumulationSpec("period_accum", period_hours, str(step_range or ""), start_hour)
        if field_kind == "radiation" and unit in ("w m**-2", "w/m**2"):
            return AccumulationSpec("avg_flux", period_hours, str(step_range or ""), start_hour)
        raise ProcessingError(
            f"Unsupported GFS {field_kind} semantics: stepType={step_type!r}, "
            f"stepRange={step_range!r}, units={units!r}"
        )
    raise ProcessingError(f"Unsupported source for accumulation conversion: {source!r}")


def precipitation_scale_to_mm(units: str | None) -> float:
    """Multiplier converting raw precipitation units to millimetres."""
    unit = _normalise_unit(units)
    if unit in _UNIT_FACTORS:
        return _UNIT_FACTORS[unit]
    raise ProcessingError(f"Unsupported precipitation units: {units!r}")


def period_accum_to_hourly_rate(
    values: Any,
    *,
    period_hours: float,
    scale: float = 1.0,
    flags: list[set[str]] | None = None,
    missing_flag: str | None = None,
) -> np.ndarray:
    """Convert a period accumulation (e.g. GFS ``114-120``) to an hourly rate."""
    if period_hours <= 0 or not math.isfinite(period_hours):
        raise ProcessingError(f"Invalid period_hours={period_hours!r}")
    arr = sanitize_values(
        values, name="precipitation", flags=flags,
        invalid_flag="invalid_raw_precip", missing_flag=missing_flag,
    )
    return arr * scale / period_hours


def cumulative_diff_to_hourly_rate(
    values: Any,
    times: Iterable[Any],
    *,
    scale: float = 1.0,
    previous_value: Any = None,
    previous_time: Any = None,
    negative_tolerance: float = 1e-6,
    field_kind: str = "precip",
    flags: list[set[str]] | None = None,
) -> np.ndarray:
    """Difference cumulative values and divide by the actual elapsed hours.

    Used for ERA5 accumulations and cumulative-since-run GFS fields. The first
    element of a chunk has a defined rate only when ``previous_value`` and
    ``previous_time`` are supplied (carry-over from the preceding Bronze file);
    otherwise it is NaN with ``missing_accumulation_start``. Negative
    differences are treated as invalid (``negative_accumulation``), never
    silently clamped or interpolated. ``previous_value`` may be an array when
    differencing a spatial slice against the previous Bronze chunk.
    """
    arr = sanitize_values(values, name="accumulation")
    time_index = pd.DatetimeIndex(times)
    if len(arr) != len(time_index):
        raise ProcessingError(
            f"Accumulation/times length mismatch: {len(arr)} != {len(time_index)}"
        )
    if len(arr) == 0:
        return arr.copy()

    n = len(arr)
    if flags is not None and len(flags) < n:
        raise ProcessingError("flags list shorter than values")

    invalid_flag = f"invalid_raw_{field_kind}"
    out = np.full(n, np.nan, dtype="float64")
    for i in range(n):
        if flags is not None:
            flags[i].add("differenced_accumulation")
        if i == 0:
            prev_val = previous_value
            prev_time = previous_time
        else:
            prev_val = arr[i - 1]
            prev_time = time_index[i - 1]
        if prev_val is None or prev_time is None:
            if flags is not None:
                flags[i].add("missing_accumulation_start")
            continue
        prev_arr = np.broadcast_to(
            np.asarray(prev_val, dtype="float64"), arr[i].shape
        )
        delta_hours = (time_index[i] - pd.Timestamp(prev_time)).total_seconds() / 3600.0
        if delta_hours <= 0:
            if flags is not None:
                flags[i].add("invalid_time_interval")
            continue
        if abs(delta_hours - 1.0) > 1e-6 and flags is not None:
            flags[i].add(f"non_hourly_interval_{delta_hours:g}h")
        diff = (arr[i] - prev_arr) * scale
        valid = np.isfinite(prev_arr) & np.isfinite(arr[i])
        bad = valid & (diff < -negative_tolerance)
        invalid = ~valid
        if flags is not None:
            for idx in np.flatnonzero(bad.reshape(-1)):
                flags[i].add("negative_accumulation")
            for idx in np.flatnonzero(invalid.reshape(-1)):
                flags[i].add(invalid_flag)
        out[i] = np.where(valid & ~bad, np.maximum(0.0, diff) / delta_hours, np.nan)
    return out


def radiation_to_wm2(
    values: Any,
    times: Iterable[Any],
    *,
    spec: AccumulationSpec,
    units: str | None = None,
    previous_value: Any = None,
    previous_time: Any = None,
    flags: list[set[str]] | None = None,
) -> np.ndarray:
    """Normalize radiation to average W m**-2 using the known interval.

    ``avg_flux`` values (GFS ``DSWRF`` in W m**-2) are already averaged fluxes
    and are returned unchanged. ``avg_energy`` / ERA5 J m**-2 accumulations
    are differenced if cumulative and divided by the interval in seconds.
    """
    arr = sanitize_values(values, name="radiation", flags=flags, invalid_flag="invalid_raw_radiation")
    unit = _normalise_unit(units)
    if spec.kind == "avg_flux":
        if unit not in ("w m**-2", "w/m**2", "wm-2", ""):
            raise ProcessingError(f"avg_flux spec but radiation units are {units!r}")
        return arr
    if spec.kind in ("period_accum", "avg_energy", "cumulative_accum"):
        if unit not in ("j m**-2", "j/m**2", "j m-2", ""):
            raise ProcessingError(f"Expected J m**-2 radiation accumulation, got {units!r}")
        if spec.kind == "cumulative_accum":
            return cumulative_diff_to_hourly_rate(
                arr, times, scale=1.0 / 3600.0,
                previous_value=previous_value, previous_time=previous_time,
                negative_tolerance=1.0, field_kind="radiation",
                flags=flags,
            )
        # Period energy total (J m**-2) over a known period in hours.
        if not spec.period_hours or spec.period_hours <= 0:
            raise ProcessingError("Radiation energy without a valid period")
        out = arr / (spec.period_hours * 3600.0)
        bad = np.isfinite(out) & (out < 0)
        if np.any(bad) and flags is not None:
            for idx in np.flatnonzero(bad):
                flags[idx].add("negative_accumulation")
        return np.where(bad, np.nan, out)
    raise ProcessingError(f"Unsupported radiation AccumulationSpec kind={spec.kind!r}")


def apply_quality_control(
    values: Any,
    field: str,
    flags: list[set[str]] | None = None,
    *,
    bounds: tuple[float, float] | None = None,
    invalid_flag: str | None = None,
) -> np.ndarray:
    """Replace non-finite and out-of-range values with NaN and record flags."""
    arr = sanitize_values(
        values, name=field, flags=flags,
        invalid_flag=invalid_flag or f"invalid_{field}",
        missing_flag=f"missing_{field}",
    )
    low, high = bounds if bounds is not None else VALID_RANGES.get(field, (-np.inf, np.inf))
    bad = np.isfinite(arr) & ((arr < low) | (arr > high))
    if np.any(bad):
        arr = np.where(bad, np.nan, arr)
        if flags is not None:
            for idx in np.flatnonzero(bad):
                flags[idx].add(f"out_of_range_{field}")
    return arr


def combine_flags(flag_sets: Iterable[set[str]]) -> list[str]:
    """Merge per-cell flag sets into deterministically sorted lists."""
    return [sorted(s) for s in flag_sets]
