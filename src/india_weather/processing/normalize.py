"""Normalize raw ERA5/GFS grids to a canonical schema - skeleton.

Purpose:
- Open NetCDF/GRIB2 and normalize units (K->C, J/m^2->W/m^2, Pa->hPa).
- Convert accumulated variables (precip, radiation) to hourly values.
- Standardize timestamps to UTC and variable names to the target model.

Implementation intentionally deferred.
"""

from __future__ import annotations

from pathlib import Path

from india_weather.utils.exceptions import ProcessingError
from india_weather.utils.logging import get_logger

log = get_logger(__name__)


def normalize_era5(raw_path: str | Path):
    """Normalize an ERA5 NetCDF file to the canonical grid schema."""
    raise ProcessingError("normalize_era5() is not implemented yet.")


def normalize_gfs(raw_path: str | Path, *, run_time_utc: str):
    """Normalize a GFS GRIB2 file/step to the canonical grid schema."""
    raise ProcessingError("normalize_gfs() is not implemented yet.")
