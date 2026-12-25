"""Deterministic selection views over overlapping/revised data - skeleton.

Purpose:
- Resolve multiple GFS forecast runs covering the same valid hour
  ("latest_as_of" / "forecast at the time") while retaining all runs.
- Resolve ERA5T (preliminary) vs ERA5 final revisions with explicit precedence.

This module contains no I/O; it operates on canonical rows/dataframes.

Implementation intentionally deferred.
"""

from __future__ import annotations

from typing import Any

from india_weather.utils.exceptions import ProcessingError
from india_weather.utils.logging import get_logger

log = get_logger(__name__)


def select_forecast_latest_as_of(forecast_rows: Any, *, as_of_utc: str):
    """Pick the latest forecast run per valid hour where run_time <= as_of."""
    raise ProcessingError("select_forecast_latest_as_of() is not implemented yet.")


def select_reanalysis_best(reanalysis_rows: Any, *, prefer: str = "era5_final"):
    """Pick preferred reanalysis version per valid hour (final over ERA5T)."""
    raise ProcessingError("select_reanalysis_best() is not implemented yet.")
