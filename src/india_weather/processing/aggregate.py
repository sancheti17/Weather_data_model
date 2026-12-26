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


_LEGACY_SCALARS = ["t2m_c", "td2m_c", "rh_pct", "gust_ms", "precip_mm", "ssrd_wm2",
                   "precip_mm_hr", "ghi_wm2", "tcc_pct", "msl_hpa"]
_LEGACY_VECTORS = ["u10_ms", "v10_ms", "u100_ms", "v100_ms"]


def aggregate_to_regions(*, grid: Any, weights: Any, geo_type: str, metadata: dict[str, Any] | None = None):
    """Aggregate grid rows to regions.

    Canonical path: ``weights`` is a DataFrame from
    :mod:`india_weather.geospatial.weights` → delegates to
    :func:`aggregate_grid_to_geographies`. Legacy path (main/PR #6
    ``geo.weights.build_area_weights`` dict format with ``grid_lats`` /
    ``grid_lons`` / ``geometries``) is also supported for compatibility.
    """
    if isinstance(weights, pd.DataFrame):
        return aggregate_grid_to_geographies(grid, weights, geo_level=geo_type)
    if not isinstance(weights, dict):
        raise ProcessingError("aggregate_to_regions requires DataFrame or legacy dict weights")
    if grid is None or (isinstance(grid, pd.DataFrame) and grid.empty):
        raise ProcessingError("Cannot aggregate an empty grid")
    ys = list(weights["grid_lats"])
    xs = list(weights["grid_lons"])
    lookup = {(float(y), float(x)): i for i, (y, x) in enumerate(
        (y, x) for y in ys for x in xs)}
    g = grid.copy()
    lat_col = "lat" if "lat" in g.columns else "latitude"
    lon_col = "lon" if "lon" in g.columns else "longitude"
    if "cell_index" not in g.columns:
        g["cell_index"] = [lookup.get((float(y), float(x)))
                           for y, x in zip(g[lat_col], g[lon_col])]
    groups = [c for c in ("source", "product", "run_time_utc", "valid_time_utc",
                          "version", "lead_hours", "ingested_at_utc") if c in g.columns]
    out: list[dict[str, Any]] = []
    for region in weights["geometries"].values():
        w = pd.DataFrame(region["weights"])
        part = g.merge(w, on="cell_index", how="inner")
        if part.empty:
            continue
        for key, sub in part.groupby(groups, dropna=False, sort=False):
            key_tuple = key if isinstance(key, tuple) else (key,)
            row: dict[str, Any] = dict(zip(groups, key_tuple))
            for col in _LEGACY_SCALARS + _LEGACY_VECTORS:
                if col in sub.columns:
                    v = sub[col].notna()
                    row[col] = (float(np.average(sub.loc[v, col], weights=sub.loc[v, "weight"]))
                                if v.any() else np.nan)
            if pd.notna(row.get("u10_ms")) and pd.notna(row.get("v10_ms")):
                row["wind10m_ms"] = float(np.hypot(row["u10_ms"], row["v10_ms"]))
                row["wind10m_dir_deg"] = float(
                    (270 - np.degrees(np.arctan2(row["v10_ms"], row["u10_ms"]))) % 360)
            if pd.notna(row.get("u100_ms")) and pd.notna(row.get("v100_ms")):
                row["wind100m_ms"] = float(np.hypot(row["u100_ms"], row["v100_ms"]))
            row.update({
                "geo_type": geo_type, "geo_id": region["geo_id"],
                "geo_name": region.get("geo_name", ""), "state_code": region.get("state_code", ""),
                "state_name": region.get("state_name", ""),
                "source_cell_count": int(sub["cell_index"].nunique()),
                "agg_method": region.get("agg_method", "area_weighted"),
                "coverage_fraction": region.get("coverage_fraction", 0),
                "qc_flags": [] if region.get("agg_method", "area_weighted") == "area_weighted" else ["nearest_fallback"],
            })
            if metadata:
                row.update(metadata)
            out.append(row)
    if not out:
        raise ProcessingError(f"No {geo_type} aggregates produced; check coordinate alignment")
    return pd.DataFrame(out)


def aggregate_to_districts(*, grid: Any, weights: Any, metadata: dict[str, Any] | None = None):
    """Aggregate a normalized Silver grid frame to district-level hourly rows."""
    if isinstance(weights, dict):
        return aggregate_to_regions(grid=grid, weights=weights, geo_type="district", metadata=metadata)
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
