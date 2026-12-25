"""Aggregate gridded weather to district/state hourly series - skeleton.

Purpose:
- Apply area weights to produce hourly district and state values.
- Aggregate wind as vector components (u/v) then recompute speed/direction.
- Attach provenance (source_cell_count, agg_method, version, run_time_utc).

Implementation intentionally deferred.
"""

from __future__ import annotations

from typing import Any

from india_weather.utils.exceptions import ProcessingError
from india_weather.utils.logging import get_logger

log = get_logger(__name__)


def aggregate_to_districts(*, grid: Any, weights: Any, metadata: dict[str, Any]):
    """Aggregate a normalized grid to district-level hourly rows."""
    raise ProcessingError("aggregate_to_districts() is not implemented yet.")


def aggregate_to_states(*, district_rows: Any, state_boundaries: Any, metadata: dict[str, Any]):
    """Roll up district rows to state-level hourly rows (area-weighted)."""
    raise ProcessingError("aggregate_to_states() is not implemented yet.")
