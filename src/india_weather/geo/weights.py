"""Area-weighted grid-to-geometry weights - skeleton.

Purpose:
- Build a reusable weight matrix mapping grid cells to districts/states.
- Use an equal-area CRS for correct area computation.
- Support fallback to nearest-cell for tiny geometries.

The weight artifact is versioned so aggregation is deterministic and cheap.

Implementation intentionally deferred.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping

from india_weather.utils.exceptions import GeoError
from india_weather.utils.logging import get_logger

log = get_logger(__name__)


def build_area_weights(*, grid_lats, grid_lons, geometries, area_crs: str):
    """Compute area-intersection weights between grid cells and geometries.

    Returns a structure mapping geometry_id -> [(cell_index, weight), ...].

    Raises:
        GeoError: if CRS/geometry operations fail.
    """
    raise GeoError("build_area_weights() is not implemented yet.")


def save_weights(weights: Any, path: str | Path) -> None:
    """Persist computed weights for reuse."""
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    raise GeoError("save_weights() is not implemented yet.")


def load_weights(path: str | Path) -> Any:
    """Load a previously computed weights artifact."""
    path = Path(path)
    if not path.exists():
        raise GeoError(f"Weights artifact not found: {path}")
    raise GeoError("load_weights() is not implemented yet.")
