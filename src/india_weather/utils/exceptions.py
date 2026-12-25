"""Project-specific exception types.

Use these to make failure modes explicit and catchable at pipeline boundaries.
Do not raise bare Exception from project code.
"""

from __future__ import annotations


class IndiaWeatherError(Exception):
    """Base exception for the India Weather Intelligence Platform."""


class ConfigError(IndiaWeatherError):
    """Raised when configuration is missing, invalid, or inconsistent."""


class IngestionError(IndiaWeatherError):
    """Raised when downloading or validating a source dataset fails."""


class ProcessingError(IndiaWeatherError):
    """Raised when transformation/aggregation of weather data fails."""


class GeoError(IndiaWeatherError):
    """Raised when geographic inputs (boundaries, CRS, weights) are invalid."""
