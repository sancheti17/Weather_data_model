"""Aggregate gridded weather to district/state hourly series.

Delegates to :mod:`india_weather.geospatial` (area-weighted intersection in
EPSG:7755, vector-mean wind, nearest-centre fallback for uncovered areas).
The legacy function signatures from the scaffold are preserved.
"""

from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd

from india_weather.geospatial.aggregate import aggregate_grid_to_geographies
from india_weather.utils.exceptions import ProcessingError
from india_weather.utils.logging import get_logger

log = get_logger(__name__)


def aggregate_to_districts(*, grid: Any, weights: Any, metadata: dict[str, Any] | None = None):
    """Aggregate a normalized Silver grid frame to district-level hourly rows."""
    if not isinstance(grid, pd.DataFrame) or not isinstance(weights, pd.DataFrame):
        raise ProcessingError("aggregate_to_districts requires grid and weights DataFrames")
    return aggregate_grid_to_geographies(grid, weights, geo_level="district")


def aggregate_to_states(
    *,
    district_rows: Any = None,
    weights: Any = None,
    state_weights: Any = None,
    grid: Any = None,
    state_boundaries: Any = None,
    metadata: dict[str, Any] | None = None,
):
    """Roll up to state-level hourly rows.

    Preferred path: ``grid`` + ``state_weights`` (direct cell-to-state area
    weights, equivalent to the district rollup when districts partition the
    state).  Fallback: area-weighted rollup of ``district_rows`` using each
    district's ``geo_area_km2``.
    """
    if grid is not None and (state_weights is not None or weights is not None):
        return aggregate_grid_to_geographies(grid, state_weights or weights, geo_level="state")
    if district_rows is None or not isinstance(district_rows, pd.DataFrame) or district_rows.empty:
        raise ProcessingError("aggregate_to_states requires district_rows or grid+state_weights")
    df = district_rows.copy()
    if "geo_area_km2" not in df.columns:
        raise ProcessingError("district_rows lacks geo_area_km2 needed for state rollup")
    group_cols = [c for c in (
        "state_id", "state_code", "state_name", "valid_time_utc", "source", "model",
        "product", "version", "run_time_utc", "lead_hours", "boundary_version", "area_crs",
    ) if c in df.columns]
    scalars = [c for c in (
        "t2m_c", "td2m_c", "rh_pct", "gust_ms", "precip_mm_hr", "ghi_wm2", "tcc_pct", "msl_hpa",
    ) if c in df.columns]
    def _wmean(col: str) -> pd.Series:
        values = df[col].astype(float)
        w = df["geo_area_km2"].astype(float)
        valid = np.isfinite(values) & np.isfinite(w)
        tmp = df[group_cols].copy()
        tmp["_num"] = values.where(valid, 0.0) * w.where(valid, 0.0)
        tmp["_den"] = w.where(valid, 0.0)
        sums = tmp.groupby(group_cols, sort=False, dropna=False)[["_num", "_den"]].sum()
        return sums["_num"] / sums["_den"].replace(0.0, np.nan)

    out: dict[str, Any] = {}
    for field in scalars:
        out[field] = _wmean(field)
    if {"u10_ms", "v10_ms"} <= set(df.columns):
        from india_weather.processing.transforms import compute_wind_direction, compute_wind_speed
        for u_col, v_col, speed_col, dir_col in (
            ("u10_ms", "v10_ms", "wind10m_ms", "wind10m_dir_deg"),
            ("u100_ms", "v100_ms", "wind100m_ms", None),
        ):
            if {u_col, v_col} <= set(df.columns):
                means = {u_col: _wmean(u_col), v_col: _wmean(v_col)}
                out[u_col], out[v_col] = means[u_col], means[v_col]
                out[speed_col] = compute_wind_speed(
                    means[u_col].to_numpy(float), means[v_col].to_numpy(float))
                if dir_col:
                    out[dir_col] = compute_wind_direction(
                        means[u_col].to_numpy(float), means[v_col].to_numpy(float))
    result = pd.DataFrame(out).reset_index()
    result["geo_type"] = "state"
    result["agg_method"] = "area_weighted"
    result["agg_methodology"] = "district_area_rollup"
    return result
