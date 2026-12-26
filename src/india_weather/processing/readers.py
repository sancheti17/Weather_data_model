"""Readers for raw ERA5 NetCDF and NOAA GFS GRIB2 Bronze files.

Both readers return a :class:`RawGridBundle` holding raw (unconverted) grid
arrays together with the exact units, GRIB step/accumulation attributes and
UTC timestamps needed by ``normalize.py``. No weather values are altered here
beyond converting coordinate timestamps to UTC; all unit and accumulation
conversions happen in ``transforms.py`` / ``normalize.py``.
"""

from __future__ import annotations

import warnings
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

import numpy as np
import pandas as pd
import xarray as xr

from india_weather.utils.exceptions import ProcessingError
from india_weather.utils.logging import get_logger

log = get_logger(__name__)

GRIB_READ_KEYS = [
    "shortName", "level", "typeOfLevel", "stepRange", "stepType",
    "units", "paramId", "productDefinitionTemplateNumber",
    "typeOfStatisticalProcessing",
]

# Canonical raw-key -> target Silver field naming is performed in normalize.py.
# These maps only translate *source* parameter names to canonical raw keys.
ERA5_VARIABLE_MAP: dict[str, str] = {
    "2m_temperature": "t2m",
    "2m_dewpoint_temperature": "td2m",
    "10m_u_component_of_wind": "u10",
    "10m_v_component_of_wind": "v10",
    "100m_u_component_of_wind": "u100",
    "100m_v_component_of_wind": "v100",
    "instantaneous_10m_wind_gust": "gust",
    "total_precipitation": "precip",
    "surface_solar_radiation_downwards": "radiation",
    "total_cloud_cover": "tcc",
    "mean_sea_level_pressure": "msl",
    # ecCodes-style short names (also produced by some CDS/GRIB-converted
    # NetCDF exports); units attributes are still required for conversion.
    "t2m": "t2m",
    "d2m": "td2m",
    "2d": "td2m",
    "u10": "u10",
    "v10": "v10",
    "100u": "u100",
    "100v": "v100",
    "tp": "precip",
    "ssrd": "radiation",
    "sdswrf": "radiation",
    "tcc": "tcc",
    "msl": "msl",
    "gust": "gust",
}

# (ecCodes shortName, level, typeOfLevel) -> canonical raw key
GFS_VARIABLE_MAP: dict[tuple[str, int | float, str], str] = {
    ("2t", 2, "heightAboveGround"): "t2m",
    ("2d", 2, "heightAboveGround"): "td2m",
    ("2r", 2, "heightAboveGround"): "r2_direct",
    ("10u", 10, "heightAboveGround"): "u10",
    ("10v", 10, "heightAboveGround"): "v10",
    ("u", 10, "heightAboveGround"): "u10",
    ("v", 10, "heightAboveGround"): "v10",
    ("u", 100, "heightAboveGround"): "u100",
    ("v", 100, "heightAboveGround"): "v100",
    ("100u", 100, "heightAboveGround"): "u100",
    ("100v", 100, "heightAboveGround"): "v100",
    ("gust", 0, "surface"): "gust",
    ("tp", 0, "surface"): "precip",
    ("sdswrf", 0, "surface"): "radiation",
    ("avg_sdswrf", 0, "surface"): "radiation",
    ("tcc", 0, "atmosphere"): "tcc",
    ("tcc", 0, "entireAtmosphere"): "tcc",
    ("prmsl", 0, "meanSea"): "msl",
}

_ERA5_LAT_NAMES = ("latitude", "lat")
_ERA5_LON_NAMES = ("longitude", "lon")
_ERA5_TIME_NAMES = ("valid_time", "time")


@dataclass
class RawField:
    """One raw (unconverted) meteorological parameter on a grid."""

    key: str                       # canonical raw key, e.g. 't2m', 'precip'
    values: np.ndarray             # shape (n_times, n_cells) float64
    units: str                     # native units from NetCDF/GRIB attributes
    source_name: str               # native parameter name / shortName
    level: Any = None
    type_of_level: str | None = None
    step_range: str = ""
    step_type: str | None = None
    param_id: Any = None
    statistic: int | None = None   # GRIB typeOfStatisticalProcessing


@dataclass
class RawGridBundle:
    """Raw grid data plus the metadata required for provenance."""

    source: str                    # 'ERA5' | 'GFS'
    model: str
    latitude: np.ndarray           # 1D array, shape (n_cells,)
    longitude: np.ndarray          # 1D array, shape (n_cells,)
    valid_times: pd.DatetimeIndex  # UTC, length n_times
    fields: dict[str, RawField] = field(default_factory=dict)
    run_time_utc: pd.Timestamp | None = None
    lead_hours: float | None = None
    global_attrs: dict[str, Any] = field(default_factory=dict)
    unmapped_variables: list[str] = field(default_factory=list)
    duplicate_notes: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Coordinate helpers
# ---------------------------------------------------------------------------


def _utc_index(values: Any, name: str) -> pd.DatetimeIndex:
    try:
        flat = np.asarray(values).reshape(-1)
        idx = pd.DatetimeIndex(pd.to_datetime(flat, utc=True))
    except (TypeError, ValueError) as exc:
        raise ProcessingError(f"Cannot parse {name} timestamps as UTC: {exc}") from exc
    return idx.tz_convert("UTC") if idx.tz is not None else idx


def _find_coord(ds: xr.Dataset, candidates: tuple[str, ...]) -> str | None:
    for name in candidates:
        if name in ds.coords or name in ds.dims:
            return name
    return None


def _spatial_1d(ds: xr.Dataset) -> tuple[np.ndarray, np.ndarray, tuple[str, ...]]:
    lat_name = _find_coord(ds, _ERA5_LAT_NAMES)
    lon_name = _find_coord(ds, _ERA5_LON_NAMES)
    if lat_name is None or lon_name is None:
        raise ProcessingError("Grid file has no latitude/longitude coordinates")
    lat = np.asarray(ds.coords[lat_name].values, dtype="float64")
    lon = np.asarray(ds.coords[lon_name].values, dtype="float64")
    if lat.ndim == 1 and lon.ndim == 1:
        latitude, longitude = np.meshgrid(lat, lon, indexing="ij")
        return latitude.reshape(-1), longitude.reshape(-1), (lat_name, lon_name)
    if lat.ndim == 2 and lon.ndim == 2 and lat.shape == lon.shape:
        return lat.reshape(-1), lon.reshape(-1), (lat_name, lon_name)
    raise ProcessingError(
        f"Unsupported grid coordinates: lat {lat.shape}, lon {lon.shape}"
    )


def _values_2d(da: xr.DataArray, time_name: str | None, spatial_names: tuple[str, ...]) -> np.ndarray:
    """Return array reshaped to ``(n_times, n_cells)`` in (lat, lon) order."""
    arr = np.asarray(da.values, dtype="float64")
    dims = list(da.dims)
    if time_name and time_name in dims:
        arr = np.moveaxis(arr, dims.index(time_name), 0)
        dims.remove(time_name)
    else:
        arr = arr[np.newaxis, ...]
    remaining = [d for d in dims if d not in spatial_names]
    if remaining:
        raise ProcessingError(
            f"Unexpected extra dimensions {remaining} on variable {da.name!r}; "
            "ambiguous expver/level/time selection"
        )
    spatial_axes = [dims.index(d) for d in spatial_names]
    ordered = sorted(range(arr.ndim - 1), key=lambda i: spatial_axes[i])
    rest = tuple(ordered)
    if rest != tuple(range(len(rest))):
        arr = np.transpose(arr, (0,) + tuple(i + 1 for i in rest))
    n_times = arr.shape[0]
    return arr.reshape(n_times, -1)


# ---------------------------------------------------------------------------
# ERA5 NetCDF
# ---------------------------------------------------------------------------


def _netcdf_engine() -> str | None:
    """Return the available netCDF4 engine name across xarray versions."""
    try:
        import netCDF4  # noqa: F401 - registers xarray's netCDF backend
    except ImportError as exc:
        raise ProcessingError("netCDF4 is required to read ERA5 NetCDF files") from exc
    engines = xr.backends.list_engines()
    return "netcdf4" if "netcdf4" in engines else ("netCDF4" if "netCDF4" in engines else None)


def read_era5(path: str | Path) -> RawGridBundle:
    """Read an ERA5 NetCDF file into raw grid arrays with UTC timestamps."""
    path = Path(path)
    if not path.is_file():
        raise ProcessingError(f"ERA5 Bronze file not found: {path}")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            ds = xr.open_dataset(path, engine=_netcdf_engine(), decode_times=True, decode_cf=True)
            ds.load()
            attrs = dict(ds.attrs)
            ds.close()
    except Exception as exc:
        raise ProcessingError(f"Failed to open ERA5 NetCDF {path}: {exc}") from exc

    for dim in ("expver", "number"):
        if dim in ds.dims and ds.sizes[dim] > 1:
            raise ProcessingError(
                f"ERA5 file {path.name} has ambiguous {dim} dimension "
                f"({ds.sizes[dim]} values); split expver/member before Silver normalization"
            )
        if dim in ds.dims:
            ds = ds.squeeze(dim, drop=True)

    lat_name = _find_coord(ds, _ERA5_LAT_NAMES)
    lon_name = _find_coord(ds, _ERA5_LON_NAMES)
    time_name = _find_coord(ds, _ERA5_TIME_NAMES)
    if time_name is None:
        raise ProcessingError(f"ERA5 file {path.name} has no time/valid_time coordinate")
    spatial_names = (lat_name, lon_name)
    latitude, longitude, _ = _spatial_1d(ds)
    valid_times = _utc_index(ds.coords[time_name].values, time_name)
    # ERA5 descending latitudes are fine: coordinates are preserved per cell.
    fields: dict[str, RawField] = {}
    unmapped: list[str] = []
    for name, da in ds.data_vars.items():
        key = ERA5_VARIABLE_MAP.get(str(name))
        if key is None:
            unmapped.append(str(name))
            continue
        try:
            values = _values_2d(da, time_name, spatial_names)
        except ProcessingError as exc:
            raise ProcessingError(f"ERA5 variable {name!r} in {path.name}: {exc}") from exc
        if values.shape[0] != len(valid_times):
            raise ProcessingError(
                f"ERA5 variable {name!r} time length {values.shape[0]} != "
                f"timestamp length {len(valid_times)}"
            )
        fields[key] = RawField(
            key=key,
            values=values,
            units=str(da.attrs.get("units", "")),
            source_name=str(name),
        )
    return RawGridBundle(
        source="ERA5",
        model="era5_single_levels",
        latitude=latitude,
        longitude=longitude,
        valid_times=valid_times,
        fields=fields,
        global_attrs=attrs,
        unmapped_variables=unmapped,
    )


# ---------------------------------------------------------------------------
# GFS GRIB2
# ---------------------------------------------------------------------------


def _duplicate_priority(rec: RawField) -> tuple[int, int]:
    """Higher is preferred when a GRIB file contains multiple fields of one key.

    Prefers instant over averaged TCDC, and finite hour-based accumulation
    periods over cumulative-since-run fields (e.g. ``0-5 day acc``).
    """
    step_type = (rec.step_type or "").lower()
    step_range = (rec.step_range or "").lower()
    score = 0
    if step_type == "instant":
        score += 10
    if "acc" in step_range and "day" not in step_range and "0-" not in step_range:
        score += 8
    elif "acc" in step_range and not step_range.startswith("0-"):
        score += 6
    if "avg" in step_type or "ave" in step_range:
        score += 4
    return (score, 0 if "day" not in step_range else -1)


def read_gfs(path: str | Path, *, run_time_utc: Any | None = None) -> RawGridBundle:
    """Read a GFS GRIB2 Bronze file (cfgrib via xarray) into raw grid arrays."""
    path = Path(path)
    if not path.is_file():
        raise ProcessingError(f"GFS Bronze file not found: {path}")
    try:
        import cfgrib  # noqa: F401 - registers the xarray 'cfgrib' backend
    except ImportError as exc:
        raise ProcessingError("cfgrib is required to read GFS GRIB2 files") from exc

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            datasets = cfgrib.open_datasets(
                str(path), backend_kwargs={"read_keys": GRIB_READ_KEYS}
            )
    except Exception as exc:
        raise ProcessingError(f"Failed to open GFS GRIB2 {path}: {exc}") from exc

    fields: dict[str, RawField] = {}
    duplicate_notes: list[str] = []
    unmapped: list[str] = []
    latitude: np.ndarray | None = None
    longitude: np.ndarray | None = None
    valid_times: pd.DatetimeIndex | None = None
    init_time: pd.Timestamp | None = (
        _utc_index([run_time_utc], "run_time_utc")[0] if run_time_utc is not None else None
    )

    for ds in datasets:
        if "valid_time" not in ds.coords:
            raise ProcessingError(f"GFS GRIB2 {path.name} dataset has no valid_time coordinate")
        lat_lon = _spatial_1d(ds)
        cell_lat, cell_lon, spatial_names = lat_lon
        if latitude is None:
            latitude, longitude = cell_lat, cell_lon
        elif not (np.array_equal(latitude, cell_lat) and np.array_equal(longitude, cell_lon)):
            raise ProcessingError(f"Inconsistent grid geometry inside {path.name}")
        ds_times = _utc_index(ds.coords["valid_time"].values, "valid_time")
        if valid_times is None:
            valid_times = ds_times
        elif not valid_times.equals(ds_times):
            raise ProcessingError(f"Inconsistent valid_time coordinates inside {path.name}")
        if init_time is None and "time" in ds.coords:
            init_time = _utc_index(ds.coords["time"].values[:1], "time")[0]

        for name, da in ds.data_vars.items():
            attrs = da.attrs
            short_name = str(attrs.get("GRIB_shortName", name))
            level = attrs.get("GRIB_level", 0)
            type_of_level = str(attrs.get("GRIB_typeOfLevel", ""))
            key = GFS_VARIABLE_MAP.get((short_name, level, type_of_level))
            if key is None:
                unmapped.append(f"{short_name}@{level}/{type_of_level}")
                continue
            values = _values_2d(da, None, spatial_names)
            stat = attrs.get("GRIB_typeOfStatisticalProcessing")
            rec = RawField(
                key=key,
                values=values,
                units=str(attrs.get("GRIB_units", "")),
                source_name=short_name,
                level=level,
                type_of_level=type_of_level,
                step_range=str(attrs.get("GRIB_stepRange", "")),
                step_type=str(attrs.get("GRIB_stepType", "")) or None,
                param_id=attrs.get("GRIB_paramId"),
                statistic=int(stat) if stat is not None and not np.isnan(float(stat)) else None,
            )
            existing = fields.get(key)
            if existing is not None:
                if _duplicate_priority(rec) > _duplicate_priority(existing):
                    duplicate_notes.append(
                        f"Selected {key} ({rec.step_type}, stepRange={rec.step_range!r}) "
                        f"over ({existing.step_type}, stepRange={existing.step_range!r})"
                    )
                    fields[key] = rec
                else:
                    duplicate_notes.append(
                        f"Kept {key} ({existing.step_type}, stepRange={existing.step_range!r}) "
                        f"over ({rec.step_type}, stepRange={rec.step_range!r})"
                    )
            else:
                fields[key] = rec

    if latitude is None or longitude is None or valid_times is None:
        raise ProcessingError(f"GFS GRIB2 {path.name} contains no readable grid fields")
    if init_time is None:
        raise ProcessingError(
            f"Cannot determine forecast initialization time for {path.name}; "
            "pass run_time_utc or a Bronze sidecar"
        )
    lead_hours = float((valid_times[0] - init_time).total_seconds() / 3600.0)
    return RawGridBundle(
        source="GFS",
        model="gfs_0p25",
        latitude=latitude,
        longitude=longitude,
        valid_times=valid_times,
        fields=fields,
        run_time_utc=init_time,
        lead_hours=lead_hours,
        duplicate_notes=duplicate_notes,
        unmapped_variables=sorted(set(unmapped)),
    )
