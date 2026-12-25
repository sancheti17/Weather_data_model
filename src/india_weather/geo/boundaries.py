"""District/state boundary loading - skeleton.

Purpose:
- Load India district and state GeoJSON boundaries (e.g. DataMeet/LGD-aligned).
- Filter to the configured states (Maharashtra, Goa, Sikkim).
- Validate CRS, required ID/name columns, and geometry integrity.

Implementation intentionally deferred.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping

from india_weather.utils.exceptions import GeoError
from india_weather.utils.logging import get_logger

log = get_logger(__name__)


def load_district_boundaries(
    boundary_file: str | Path,
    *,
    states: list[Mapping[str, Any]],
    geo_config: Mapping[str, Any],
):  # -> geopandas.GeoDataFrame (typed loosely to keep skeleton lightweight)
    """Load and filter district boundaries for the configured states.

    Raises:
        GeoError: if the file is missing or required fields are absent.
    """
    path = Path(boundary_file)
    if not path.exists():
        raise GeoError(
            f"District boundary file not found: {path}. "
            "Download a DataMeet/LGD GeoJSON into data/external/ (see README)."
        )
    raise GeoError(
        "load_district_boundaries() is not implemented yet. "
        "Next step: read GeoJSON with geopandas, filter to configured states, validate schema."
    )


def load_state_boundaries(
    boundary_file: str | Path,
    *,
    states: list[Mapping[str, Any]],
    geo_config: Mapping[str, Any],
):
    """Load and filter state boundaries for the configured states."""
    path = Path(boundary_file)
    if not path.exists():
        raise GeoError(f"State boundary file not found: {path}.")
    raise GeoError("load_state_boundaries() is not implemented yet.")
