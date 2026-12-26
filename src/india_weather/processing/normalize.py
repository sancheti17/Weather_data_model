"""Normalize raw ERA5 NetCDF / NOAA GFS GRIB2 files to Silver hourly grids.

Every output row is one grid cell at one valid UTC hour with explicit source,
model, product, version, run (initialization) time, ingestion time, original
(raw) values, standardized values and per-cell quality flags.

Key rules:
    - Never interpolate or fill missing data. Missing cells stay ``NaN`` and
      carry a ``missing_*`` / ``*_accumulation`` quality flag.
    - Accumulation intervals are always identified before conversion:
        * ERA5 hourly single levels: ``total_precipitation`` (m) and
          ``surface_solar_radiation_downwards`` (J/m^2) accumulate over the
          1 hour ending at valid_time, so they are scaled to mm/hour and
          divided by 3600 to W/m^2 respectively (mode ``hourly_totals``, the
          default). The first hour of each downloaded chunk is flagged
          ``first_hour_of_chunk`` because CDS resets accumulations at the
          chunk boundary. If a dataset is genuinely cumulative across the
          download, use ``accumulation_mode="cumulative_diff"`` to difference
          consecutive values (with carry-over from the preceding Bronze file).
        * GFS ``APCP`` is a period accumulation (``stepRange`` such as ``0-1``
          or ``114-120`` hours): divided by the number of hours in that period;
          cumulative-since-run fields (``0-5 day``) are differenced.
        * GFS ``DSWRF`` is an already-averaged W/m^2 flux: passed through.
    - Forecast initialization time (``run_time_utc``) is kept separate from
      ``valid_time_utc``; ``lead_hours`` is the difference. Reanalysis has
      ``run_time_utc = NaT`` and ``lead_hours = NaN``.
    - ``version`` distinguishes ERA5T / final ERA5 / GFS operational so both
      preliminary and revised Bronze files coexist append-only.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping

import numpy as np
import pandas as pd

from india_weather.processing.readers import RawGridBundle, read_era5, read_gfs
from india_weather.processing.transforms import (
   AccumulationSpec,
    apply_quality_control,
    classify_accumulation,
    combine_flags,
    compute_wind_direction,
    compute_wind_speed,
    cumulative_diff_to_hourly_rate,
    kelvin_to_celsius,
    magnus_rh,
    normalize_cloud_cover,
    normalize_pressure,
    period_accum_to_hourly_rate,
    precipitation_scale_to_mm,
    radiation_to_wm2,
    sanitize_values,
)
from india_weather.utils.exceptions import ProcessingError
from india_weather.utils.logging import get_logger

log = get_logger(__name__)

SILVER_COLUMNS: tuple[str, ...] = (
    "latitude", "longitude",
    "valid_time_utc", "run_time_utc", "lead_hours",
    "source", "model", "product", "version", "ingested_at_utc",
    "state_code", "bronze_path", "bronze_sha256",
    "precip_accum_hours", "radiation_accum_hours",
    "t2m_c", "td2m_c", "rh_pct",
    "u10_ms", "v10_ms", "wind10m_ms", "wind10m_dir_deg",
    "u100_ms", "v100_ms", "wind100m_ms",
    "gust_ms", "precip_mm_hr", "ghi_wm2", "tcc_pct", "msl_hpa",
    "raw_t2m", "raw_td2m", "raw_r2_direct",
    "raw_u10", "raw_v10", "raw_u100", "raw_v100", "raw_gust",
    "raw_precip", "raw_radiation", "raw_tcc", "raw_msl",
    "raw_units", "qc_flags", "qc_flag_count",
)

RAW_KEYS: tuple[str, ...] = (
    "t2m", "td2m", "r2_direct", "u10", "v10", "u100", "v100",
    "gust", "precip", "radiation", "tcc", "msl",
)

CANONICAL_FIELDS: tuple[str, ...] = (
    "t2m_c", "td2m_c", "rh_pct", "u10_ms", "v10_ms", "wind10m_ms",
    "wind10m_dir_deg", "u100_ms", "v100_ms", "wind100m_ms", "gust_ms",
    "precip_mm_hr", "ghi_wm2", "tcc_pct", "msl_hpa",
)


def _utc_timestamp(value: Any, default_now: bool = False) -> pd.Timestamp:
    if value is None:
        return pd.Timestamp.now(tz="UTC") if default_now else pd.NaT
    ts = pd.Timestamp(value)
    return ts.tz_convert("UTC") if ts.tzinfo is not None else ts.tz_localize("UTC")


def _load_sidecar(raw_path: str | Path, metadata: Mapping[str, Any] | None = None) -> dict[str, Any]:
    if metadata is not None:
        return dict(metadata)
    sidecar = Path(str(raw_path) + ".meta.json")
    if sidecar.is_file():
        try:
            return json.loads(sidecar.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ProcessingError(f"Unreadable Bronze sidecar {sidecar}: {exc}") from exc
    return {}


def _add_missing_flags(flags: list[set[str]], mask: np.ndarray, field: str) -> None:
    for idx in np.flatnonzero(np.asarray(mask).reshape(-1)):
        flags[idx].add(f"missing_{field}")


def _qc_scalar(
    values: np.ndarray,
    field: str,
    flags: list[set[str]],
) -> np.ndarray:
    return apply_quality_control(values, field, flags, invalid_flag=f"invalid_{field}")


def _raw_field(
    bundle: RawGridBundle,
    key: str,
    t: int,
    n_cells: int,
    flags: list[set[str]],
    raw_values: dict[str, np.ndarray],
) -> tuple[np.ndarray, RawField] | None:
    rec = bundle.fields.get(key)
    if rec is None:
        arr = np.full(n_cells, np.nan, dtype="float64")
        raw_values[f"raw_{key}"][t] = arr
        return None
    arr = sanitize_values(
        rec.values[t], flags=flags,
        invalid_flag=f"invalid_raw_{key}", missing_flag=f"missing_raw_{key}",
    )
    raw_values[f"raw_{key}"][t] = arr
    return arr, rec


def _wind_pair(
    bundle: RawGridBundle,
    u_key: str,
    v_key: str,
    t: int,
    n_cells: int,
    flags: list[set[str]],
    raw_values: dict[str, np.ndarray],
) -> tuple[np.ndarray, np.ndarray, np.ndarray | None, np.ndarray | None]:
    u = _raw_field(bundle, u_key, t, n_cells, flags, raw_values)
    v = _raw_field(bundle, v_key, t, n_cells, flags, raw_values)
    u_arr = u[0] if u is not None else np.full(n_cells, np.nan)
    v_arr = v[0] if v is not None else np.full(n_cells, np.nan)
    if u is None or v is None:
        _add_missing_flags(flags, np.isnan(u_arr) | np.isnan(v_arr), f"{u_key}_{v_key}")
        return u_arr, v_arr, None, None
    units_u = _normalise_unit_str(u[1].units)
    units_v = _normalise_unit_str(v[1].units)
    if units_u not in ("m s**-1", "m/s", "m s-1", "") or units_v not in ("m s**-1", "m/s", "m s-1", ""):
        raise ProcessingError(f"Unsupported wind units: u={u[1].units!r}, v={v[1].units!r}")
    speed = _qc_scalar(compute_wind_speed(u_arr, v_arr), "wind10m_ms" if u_key == "u10" else "wind100m_ms", flags)
    direction = _qc_scalar(compute_wind_direction(u_arr, v_arr), "wind10m_dir_deg", flags) if u_key == "u10" else np.full(n_cells, np.nan)
    return u_arr, v_arr, speed, direction


def _normalise_unit_str(units: str | None) -> str:
    return " ".join(str(units or "").strip().lower().split())


def _difference_cumulative_grid(
    cur_values: np.ndarray,
    cur_time: pd.Timestamp,
    prev_values: np.ndarray | None,
    prev_time: pd.Timestamp | None,
    *,
    scale: float,
    field_kind: str,
    flags: list[set[str]],
) -> np.ndarray:
    """Difference a cumulative grid against the preceding timestamp cell by cell.

    Delegates each cell's 2-point time series to the pure
    :func:`cumulative_diff_to_hourly_rate` transform, preserving its flags.
    ``cur_values`` is 1D (n_cells,); ``prev_values`` may be a scalar or 1D
    array of the same length.
    """
    n_cells = cur_values.shape[0]
    out = np.full(n_cells, np.nan, dtype="float64")
    if prev_values is None or prev_time is None:
        for cell_flags in flags:
            cell_flags.add("differenced_accumulation")
            cell_flags.add("missing_accumulation_start")
        return out
    prev_arr = np.broadcast_to(np.asarray(prev_values, dtype="float64"), (n_cells,))
    for c in range(n_cells):
        cell_flags: list[set[str]] = [set(), set()]
        out[c] = cumulative_diff_to_hourly_rate(
            [prev_arr[c], cur_values[c]],
            [prev_time, cur_time],
            scale=scale,
            field_kind=field_kind,
            flags=cell_flags,
        )[1]
        flags[c].update(cell_flags[1])
    return out


def normalize_bundle(
    bundle: RawGridBundle,
    *,
    metadata: Mapping[str, Any] | None = None,
    accumulation_mode: str = "hourly_totals",
    previous_cumulative: Mapping[str, tuple[pd.Timestamp, np.ndarray]] | None = None,
    version: str | None = None,
    ingested_at_utc: Any = None,
) -> pd.DataFrame:
    """Convert a :class:`RawGridBundle` into a standardized hourly grid DataFrame.

    ``accumulation_mode`` applies to ERA5 accumulated fields:
        - ``"hourly_totals"`` (default): ERA5 hourly single-level accumulations
          cover 1 hour ending at valid_time; scale m -> mm and divide J/m^2 by
          3600, without differencing.
        - ``"cumulative_diff"``: values are cumulative across the period and
          must be differenced between consecutive timestamps.

    ``previous_cumulative`` maps ``"precip"`` / ``"radiation"`` to
    ``(last_valid_time, last_raw_2d_or_1d_values)`` from the preceding Bronze
    chunk so the boundary hour is computed rather than dropped.
    """
    if accumulation_mode not in ("hourly_totals", "cumulative_diff"):
        raise ProcessingError(f"Unsupported accumulation_mode={accumulation_mode!r}")
    meta = metadata or {}
    n_times = len(bundle.valid_times)
    n_cells = len(bundle.latitude)
    if n_cells == 0 or n_times == 0:
        raise ProcessingError("Raw grid bundle has no cells or timestamps")

    run_time = _utc_timestamp(bundle.run_time_utc or meta.get("initialization_time_utc"))
    ingested = _utc_timestamp(
        ingested_at_utc
        or meta.get("acquisition_time_utc")
        or meta.get("retrieved_at_utc")
        or meta.get("ingestion_timestamp_utc"),
        default_now=True,
    )
    if version is None:
        version = str(meta.get("version") or ("gfs_oper" if bundle.source == "GFS" else "era5_final"))
    product = "forecast" if bundle.source == "GFS" else "reanalysis"
    model = str(meta.get("model") or bundle.model)
    state_code = str((meta.get("state") or {}).get("code") or meta.get("state_code") or "")
    bronze_path = str(meta.get("bronze_relative_path") or meta.get("relative_path") or meta.get("path") or "")
    bronze_sha = str(meta.get("sha256") or "")
    raw_units = {key: rec.units for key, rec in bundle.fields.items()}

    fields: dict[str, np.ndarray] = {
        name: np.full((n_times, n_cells), np.nan, dtype="float64")
        for name in CANONICAL_FIELDS
    }
    raws: dict[str, np.ndarray] = {
        f"raw_{key}": np.full((n_times, n_cells), np.nan, dtype="float64")
        for key in RAW_KEYS
    }
    precip_hours = np.full((n_times, n_cells), np.nan, dtype="float64")
    radiation_hours = np.full((n_times, n_cells), np.nan, dtype="float64")
    flag_grid: list[list[set[str]]] = [
        [set() for _ in range(n_cells)] for _ in range(n_times)
    ]

    for t in range(n_times):
        valid_time = bundle.valid_times[t]
        flags = flag_grid[t]
        lead = (
            float((valid_time - run_time).total_seconds() / 3600.0)
            if pd.notna(run_time) else np.nan
        )

        # --- Temperature and dewpoint (K -> C) -----------------------------
        t2m = _raw_field(bundle, "t2m", t, n_cells, flags, raws)
        if t2m is not None:
            fields["t2m_c"][t] = _qc_scalar(
                kelvin_to_celsius(t2m[0], units=t2m[1].units), "t2m_c", flags
            )
        td2m = _raw_field(bundle, "td2m", t, n_cells, flags, raws)
        if td2m is not None:
            fields["td2m_c"][t] = _qc_scalar(
                kelvin_to_celsius(td2m[0], units=td2m[1].units), "td2m_c", flags
            )
        _raw_field(bundle, "r2_direct", t, n_cells, flags, raws)

        # --- Relative humidity from temperature and dewpoint (Magnus) -------
        fields["rh_pct"][t] = _qc_scalar(
            magnus_rh(fields["t2m_c"][t], fields["td2m_c"][t], flags=flags),
            "rh_pct", flags,
        )

        # --- Wind components and derived speed / direction ------------------
        _, _, speed10, dir10 = _wind_pair(bundle, "u10", "v10", t, n_cells, flags, raws)
        fields["u10_ms"][t] = raws["raw_u10"][t]
        fields["v10_ms"][t] = raws["raw_v10"][t]
        if speed10 is not None:
            fields["wind10m_ms"][t] = speed10
            fields["wind10m_dir_deg"][t] = dir10
        _, _, speed100, _ = _wind_pair(bundle, "u100", "v100", t, n_cells, flags, raws)
        fields["u100_ms"][t] = raws["raw_u100"][t]
        fields["v100_ms"][t] = raws["raw_v100"][t]
        if speed100 is not None:
            fields["wind100m_ms"][t] = speed100

        # --- Wind gust ------------------------------------------------------
        gust = _raw_field(bundle, "gust", t, n_cells, flags, raws)
        if gust is not None:
            unit = _normalise_unit_str(gust[1].units)
            if unit not in ("m s**-1", "m/s", "m s-1", ""):
                raise ProcessingError(f"Unsupported gust units: {gust[1].units!r}")
            fields["gust_ms"][t] = _qc_scalar(gust[0], "gust_ms", flags)

        # --- Precipitation -> mm/hour ---------------------------------------
        precip = _raw_field(bundle, "precip", t, n_cells, flags, raws)
        if precip is not None:
            arr, rec = precip
            scale = precipitation_scale_to_mm(rec.units)
            spec = classify_accumulation(
                source=bundle.source, step_range=rec.step_range,
                step_type=rec.step_type, units=rec.units, field_kind="precip",
                era5_mode=accumulation_mode,
            )
            if spec.kind == "cumulative_accum":
                if t == 0:
                    prev = previous_cumulative.get("precip") if previous_cumulative else None
                    prev_val = prev[1] if prev else None
                    prev_time = prev[0] if prev else None
                else:
                    prev_val = raws["raw_precip"][t - 1]
                    prev_time = bundle.valid_times[t - 1]
                rate = _difference_cumulative_grid(
                    arr, valid_time, prev_val, prev_time,
                    scale=scale, field_kind="precip", flags=flags,
                )
                delta_h = float((valid_time - pd.Timestamp(prev_time)).total_seconds() / 3600.0) if prev_time is not None else np.nan
                precip_hours[t] = delta_h
            elif spec.kind == "period_accum":
                assert spec.period_hours is not None
                rate = period_accum_to_hourly_rate(arr, period_hours=spec.period_hours, scale=scale, flags=flags)
                precip_hours[t] = spec.period_hours
                if bundle.source == "ERA5":
                    for f in flags:
                        f.add("era5_1h_accum")
                        if t == 0:
                            f.add("first_hour_of_chunk")
                elif spec.period_hours != 1.0:
                    for f in flags:
                        f.add(f"precip_period_{spec.period_hours:g}h")
            else:
                raise ProcessingError(f"Unsupported precipitation spec: {spec}")
            fields["precip_mm_hr"][t] = _qc_scalar(rate, "precip_mm_hr", flags)
        else:
            for f in flags:
                f.add("missing_precip_field")

        # --- Solar radiation -> average W/m^2 -------------------------------
        rad = _raw_field(bundle, "radiation", t, n_cells, flags, raws)
        if rad is not None:
            arr, rec = rad
            spec: AccumulationSpec = classify_accumulation(
                source=bundle.source, step_range=rec.step_range,
                step_type=rec.step_type, units=rec.units, field_kind="radiation",
                era5_mode=accumulation_mode,
            )
            if spec.kind == "cumulative_accum":
                if t == 0:
                    prev = previous_cumulative.get("radiation") if previous_cumulative else None
                    prev_val = prev[1] if prev else None
                    prev_time = prev[0] if prev else None
                else:
                    prev_val = raws["raw_radiation"][t - 1]
                    prev_time = bundle.valid_times[t - 1]
                flux = _difference_cumulative_grid(
                    arr, valid_time, prev_val, prev_time,
                    scale=1.0 / 3600.0, field_kind="radiation", flags=flags,
                )
                delta_h = float((valid_time - pd.Timestamp(prev_time)).total_seconds() / 3600.0) if prev_time is not None else np.nan
                radiation_hours[t] = delta_h
            else:
                flux = radiation_to_wm2(
                    arr, np.full(n_cells, valid_time), spec=spec, units=rec.units, flags=flags
                )
                if spec.period_hours is not None:
                    radiation_hours[t] = spec.period_hours
                else:
                    radiation_hours[t] = np.nan
                    for f in flags:
                        f.add("radiation_interval_unverified")
                if bundle.source == "ERA5":
                    for f in flags:
                        f.add("era5_1h_accum")
                        if t == 0:
                            f.add("first_hour_of_chunk")
                elif spec.period_hours is not None and spec.period_hours != 1.0:
                    for f in flags:
                        f.add(f"radiation_period_{spec.period_hours:g}h")
            fields["ghi_wm2"][t] = _qc_scalar(flux, "ghi_wm2", flags)
        else:
            for f in flags:
                f.add("missing_radiation_field")

        # --- Total cloud cover -> percent -----------------------------------
        tcc = _raw_field(bundle, "tcc", t, n_cells, flags, raws)
        if tcc is not None:
            unit = _normalise_unit_str(tcc[1].units)
            if not unit:
                raise ProcessingError("Cannot normalize cloud cover without units (fraction vs percent)")
            fields["tcc_pct"][t] = _qc_scalar(
                normalize_cloud_cover(tcc[0], units=tcc[1].units), "tcc_pct", flags
            )

        # --- Mean sea level pressure -> hPa ----------------------------------
        msl = _raw_field(bundle, "msl", t, n_cells, flags, raws)
        if msl is not None:
            fields["msl_hpa"][t] = _qc_scalar(
                normalize_pressure(msl[0], units=msl[1].units), "msl_hpa", flags
            )

        for key in ("t2m", "td2m", "r2_direct", "u10", "v10", "u100", "v100", "gust", "tcc", "msl"):
            if key not in bundle.fields:
                for f in flags:
                    f.add(f"missing_{key}")

        if version == "era5t":
            for f in flags:
                f.add("preliminary")

    # Flatten to long/tidy grid-level rows, one row per (cell, valid hour).
    n_rows = n_times * n_cells
    lat_flat = np.tile(bundle.latitude, n_times)
    lon_flat = np.tile(bundle.longitude, n_times)
    valid_flat = pd.DatetimeIndex(np.repeat(bundle.valid_times, n_cells), tz="UTC")
    if pd.notna(run_time):
        run_flat = np.full(n_rows, run_time)
        lead_flat = np.repeat(
            (bundle.valid_times - run_time).total_seconds().to_numpy() / 3600.0,
            n_cells,
        )
    else:
        run_flat = np.full(n_rows, pd.NaT)
        lead_flat = np.full(n_rows, np.nan, dtype="float64")

    frame: dict[str, Any] = {
        "latitude": lat_flat,
        "longitude": lon_flat,
        "valid_time_utc": valid_flat,
        "run_time_utc": pd.to_datetime(run_flat, utc=True),
        "lead_hours": lead_flat,
        "source": np.full(n_rows, bundle.source, dtype=object),
        "model": np.full(n_rows, model, dtype=object),
        "product": np.full(n_rows, product, dtype=object),
        "version": np.full(n_rows, version, dtype=object),
        "ingested_at_utc": pd.DatetimeIndex([ingested] * n_rows),
        "state_code": np.full(n_rows, state_code, dtype=object),
        "bronze_path": np.full(n_rows, bronze_path, dtype=object),
        "bronze_sha256": np.full(n_rows, bronze_sha, dtype=object),
        "precip_accum_hours": precip_hours.reshape(-1),
        "radiation_accum_hours": radiation_hours.reshape(-1),
    }
    for name, arr in fields.items():
        frame[name] = arr.reshape(-1)
    for name, arr in raws.items():
        frame[name] = arr.reshape(-1)
    frame["raw_units"] = np.full(n_rows, json.dumps(raw_units, sort_keys=True), dtype=object)
    qc_flags = combine_flags(f for ts in flag_grid for f in ts)
    frame["qc_flags"] = pd.Series(qc_flags, dtype=object)
    frame["qc_flag_count"] = np.asarray([len(f) for f in qc_flags], dtype="int16")

    return pd.DataFrame(frame, columns=SILVER_COLUMNS)


def cumulative_carry(bundle: RawGridBundle) -> dict[str, tuple[pd.Timestamp, np.ndarray]]:
    """Return the last raw cumulative value per cell for carry-over to the next chunk."""
    carry: dict[str, tuple[pd.Timestamp, np.ndarray]] = {}
    last_time = bundle.valid_times[-1]
    for key in ("precip", "radiation"):
        rec = bundle.fields.get(key)
        if rec is not None and key in ("precip", "radiation"):
            carry[key] = (last_time, sanitize_values(rec.values[-1]))
    return carry


# ---------------------------------------------------------------------------
# Public source-specific entry points
# ---------------------------------------------------------------------------


def normalize_era5(
    raw_path: str | Path,
    *,
    metadata: Mapping[str, Any] | None = None,
    accumulation_mode: str = "hourly_totals",
    previous_cumulative: Mapping[str, tuple[pd.Timestamp, np.ndarray]] | None = None,
    version: str | None = None,
    ingested_at_utc: Any = None,
) -> pd.DataFrame:
    """Normalize an ERA5 Bronze NetCDF file to standardized hourly grid rows."""
    meta = _load_sidecar(raw_path, metadata)
    bundle = read_era5(raw_path)
    return normalize_bundle(
        bundle, metadata=meta, accumulation_mode=accumulation_mode,
        previous_cumulative=previous_cumulative, version=version,
        ingested_at_utc=ingested_at_utc,
    )


def normalize_gfs(
    raw_path: str | Path,
    *,
    run_time_utc: Any | None = None,
    metadata: Mapping[str, Any] | None = None,
    version: str | None = None,
    ingested_at_utc: Any = None,
    variables: Any = None,
) -> pd.DataFrame:
    """Normalize a GFS Bronze GRIB2 file to standardized hourly grid rows.

    ``run_time_utc`` overrides the initialization time in the Bronze sidecar /
    GRIB ``time`` coordinate.
    """
    # ``variables`` accepted for compatibility with the legacy pipeline
    # signature (src/india_weather/pipeline.py); variable selection happens
    # at Bronze ingestion time, so it is not re-applied here.
    _ = variables
    meta = _load_sidecar(raw_path, metadata)
    init = run_time_utc or meta.get("initialization_time_utc")
    bundle = read_gfs(raw_path, run_time_utc=init)
    return normalize_bundle(
        bundle, metadata=meta, version=version or "gfs_oper",
        ingested_at_utc=ingested_at_utc,
    )


# ---------------------------------------------------------------------------
# Compatibility helpers (legacy pipeline API from main, PR #6)
#
# The canonical Silver schema above (latitude/longitude, raw_* retention,
# 45 columns) supersedes the legacy ``lat``/``lon`` + ``_tp_accum_m`` schema.
# These helpers keep the legacy entry points working on generic frames:
#   - ``_step_range_hours``: duration parser returning None when unknown.
#   - ``finalize_era5_accumulations``: differences *legacy* cumulative
#     ``_tp_accum_m`` / ``_ssrd_accum_jm2`` columns when present; canonical
#     frames (already hourly totals) pass through deduped/sorted unchanged.
#   - ``interpolate_point_weather``: bilinear point interpolation over
#     ``lat``/``lon`` or ``latitude``/``longitude`` grid frames.
# ---------------------------------------------------------------------------


def _step_range_hours(step_range: Any) -> float | None:
    """Return the duration in hours encoded by a GRIB stepRange, else None."""
    from india_weather.processing.transforms import parse_step_range

    if step_range is None or (isinstance(step_range, float) and np.isnan(step_range)):
        return None
    try:
        _start, duration, _unit = parse_step_range(str(step_range))
    except ProcessingError:
        return None
    return float(duration) if duration and duration > 0 else None


def finalize_era5_accumulations(frame: pd.DataFrame) -> pd.DataFrame:
    """Difference legacy cumulative ERA5 columns into hourly rates.

    Only applies when ``_tp_accum_m`` / ``_ssrd_accum_jm2`` columns exist
    (legacy schema). Canonical Silver frames carry already-converted hourly
    totals and are returned deduplicated/sorted without differencing.
    """
    if frame is None or frame.empty:
        return frame
    dkeys = [c for c in ("source", "version", "lat", "lon", "latitude", "longitude",
                         "valid_time_utc") if c in frame.columns]
    d = frame.drop_duplicates(dkeys, keep="last") if dkeys else frame.copy()
    sort_cols = [c for c in ("source", "version", "lat", "lon", "latitude", "longitude",
                             "valid_time_utc") if c in d.columns]
    if sort_cols:
        d = d.sort_values(sort_cols).copy()
    groups = [c for c in ("source", "version", "lat", "lon", "latitude", "longitude")
              if c in d.columns]
    for col, out, scale in (("_tp_accum_m", "precip_mm", 1000.0),
                            ("_ssrd_accum_jm2", "ssrd_wm2", 1.0 / 3600.0)):
        if col not in d.columns:
            continue
        delta = d.groupby(groups, dropna=False)[col].diff() if groups else d[col].diff()
        first = (d.groupby(groups, dropna=False).cumcount().eq(0) if groups
                 else pd.Series(range(len(d)), index=d.index) == 0)
        reset = delta.lt(-1e-8)
        delta.loc[reset] = d.loc[reset, col]
        delta.loc[first] = np.nan
        d[out] = delta.clip(lower=0) * scale
        if "qc_flags" in d.columns:
            for idx in d.index[reset]:
                d.at[idx, "qc_flags"] = list(d.at[idx, "qc_flags"] or []) + ["accumulation_reset"]
        else:
            d["qc_flags"] = [[] for _ in range(len(d))]
            for idx in d.index[reset]:
                d.at[idx, "qc_flags"] = ["accumulation_reset"]
    return d


def interpolate_point_weather(
    grid: pd.DataFrame, *, latitude: float, longitude: float
) -> pd.DataFrame:
    """Bilinearly interpolate grid weather to an arbitrary point.

    Accepts ``lat``/``lon`` or ``latitude``/``longitude`` columns. Rows are
    grouped by all non-coordinate, non-numeric columns (source, run, valid
    time, version, …); numeric weather columns are interpolated per group.
    """
    if grid is None or grid.empty:
        raise ProcessingError("Cannot interpolate point weather from an empty grid")
    lat_col = "lat" if "lat" in grid.columns else "latitude"
    lon_col = "lon" if "lon" in grid.columns else "longitude"
    if lat_col not in grid.columns or lon_col not in grid.columns:
        raise ProcessingError("Grid frame lacks lat/lon (or latitude/longitude) columns")
    numeric_cols = [
        c for c in grid.select_dtypes(include=[np.number]).columns
        if c not in (lat_col, lon_col)
    ]
    id_cols = [c for c in grid.columns if c not in numeric_cols and c not in (lat_col, lon_col)]
    rows: list[dict[str, Any]] = []
    grouped = grid.groupby(id_cols, dropna=False, sort=False) if id_cols else [((), grid)]
    for key, grp in grouped:
        key_tuple = key if isinstance(key, tuple) else (key,)
        ys = np.sort(grp[lat_col].unique().astype(float))
        xs = np.sort(grp[lon_col].unique().astype(float))
        if ys.size < 2 or xs.size < 2:
            raise ProcessingError("Point interpolation needs at least a 2x2 grid per group")
        y0 = int(np.searchsorted(ys, latitude).clip(1, ys.size - 1))
        x0 = int(np.searchsorted(xs, longitude).clip(1, xs.size - 1))
        y1, x1 = y0 - 1, x0 - 1
        wy = (latitude - ys[y1]) / (ys[y0] - ys[y1]) if ys[y0] != ys[y1] else 0.0
        wx = (longitude - xs[x1]) / (xs[x0] - xs[x1]) if xs[x0] != xs[x1] else 0.0
        wy, wx = float(np.clip(wy, 0.0, 1.0)), float(np.clip(wx, 0.0, 1.0))
        pivots = {
            col: grp.pivot_table(index=lat_col, columns=lon_col, values=col, aggfunc="first")
            for col in numeric_cols
        }
        row: dict[str, Any] = dict(zip(id_cols, key_tuple))
        for col, piv in pivots.items():
            def _v(yy: float, xx: float) -> float:
                try:
                    return float(piv.loc[yy, xx])
                except Exception:
                    return np.nan

            vals = np.array([_v(ys[y1], xs[x1]), _v(ys[y1], xs[x0]),
                             _v(ys[y0], xs[x1]), _v(ys[y0], xs[x0])], dtype="float64")
            weights = np.array([(1 - wy) * (1 - wx), (1 - wy) * wx, wy * (1 - wx), wy * wx])
            valid = np.isfinite(vals)
            row[col] = float(np.sum(vals[valid] * weights[valid]) / np.sum(weights[valid])) if valid.any() and np.sum(weights[valid]) > 0 else np.nan
        row["latitude"] = float(latitude)
        row["longitude"] = float(longitude)
        rows.append(row)
    return pd.DataFrame(rows)
