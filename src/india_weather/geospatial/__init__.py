"""Geospatial processing: Silver hourly grids -> district/state Gold datasets.

Public API:
    load_boundaries / load_boundaries_pair / dissolve_states
    build_grid_cells / grid_cells_from_frame / compute_weights
    aggregate_grid_to_geographies / validate_coverage
    build_gold / read_silver (pipeline CLI: ``python -m india_weather.geospatial.pipeline``)
"""

from india_weather.geospatial.aggregate import (
    GOLD_COLUMNS,
    aggregate_grid_to_geographies,
    validate_coverage,
)
from india_weather.geospatial.boundaries import (
    AREA_CRS,
    dissolve_states,
    filter_states,
    load_boundaries,
    load_boundaries_pair,
)
from india_weather.geospatial.weights import (
    build_grid_cells,
    compute_weights,
    grid_cells_from_frame,
)

__all__ = [
    "AREA_CRS",
    "GOLD_COLUMNS",
    "aggregate_grid_to_geographies",
    "build_grid_cells",
    "compute_weights",
    "dissolve_states",
    "filter_states",
    "grid_cells_from_frame",
    "load_boundaries",
    "load_boundaries_pair",
    "validate_coverage",
]
