"""Grid-cell construction and area-weighted spatial weights.

Method (per DESIGN.md §7), all areas computed in an equal-area CRS
(EPSG:7755, India LAEA) — never in degrees:

1. Weather grid *centres* (Silver ``latitude``/``longitude``) are turned into
   cell polygons whose edges lie midway between adjacent centres (half-spacing
   at the domain edges).
2. Cells are intersected with district/state polygons projected to the
   equal-area CRS.  ``intersection_area_km2`` is the true km² overlap.
3. ``weight_fraction_of_geo = intersection_area / geo_area`` (sums to the
   coverage fraction, ≤ 1); ``weight_normalized`` renormalizes the
   intersecting cells to sum to 1 and is what aggregation multiplies by.
4. Coastal handling: intersections are clipped to the (land) district
   polygon itself, so offshore portions of coastal cells contribute nothing.
5. Small/uncovered districts: when a district has no intersection (or
   coverage below ``fallback_below``), the documented fallback is the nearest
   cell centre to the district representative point, recorded with
   ``agg_method='nearest'``, ``is_fallback=True`` and its distance.  When
   fallback is disabled the district simply gets no weight rows and coverage
   validation flags it — values are never fabricated.
6. Mountainous terrain (e.g. Sikkim): area weights remain geometrically
   correct, but 0.25° cells smooth sub-grid elevation effects.  No DEM/lapse
   correction is applied (no elevation input in Silver); districts whose
   area is smaller than one cell are flagged ``smaller_than_cell`` in the
   weights/aggregate QC so consumers know elevation-driven variation is
   under-resolved rather than pretending otherwise.
"""

from __future__ import annotations

from typing import Any

import geopandas as gpd
import numpy as np
import pandas as pd
from shapely.geometry import Point, Polygon

from india_weather.geospatial.boundaries import AREA_CRS
from india_weather.utils.exceptions import ProcessingError
from india_weather.utils.logging import get_logger

log = get_logger(__name__)

AGG_METHODOLOGY_AREA = "area_weighted_intersection_equal_area"
AGG_METHODOLOGY_NEAREST = "nearest_cell_fallback"


def _edges(centres: np.ndarray, name: str) -> np.ndarray:
    """Cell edges from sorted unique centres: midpoints, half-step at ends."""
    uniq = np.unique(np.asarray(centres, dtype="float64"))
    if uniq.size == 0:
        raise ProcessingError(f"No {name} coordinates supplied")
    if uniq.size == 1:
        raise ProcessingError(
            f"Cannot infer {name} cell size from a single coordinate; "
            "supply at least two distinct grid columns/rows"
        )
    if not np.all(np.diff(uniq) > 0):
        raise ProcessingError(f"{name} coordinates must be strictly increasing when sorted")
    mids = (uniq[:-1] + uniq[1:]) / 2.0
    first_step = uniq[1] - uniq[0]
    last_step = uniq[-1] - uniq[-2]
    return np.concatenate([[uniq[0] - first_step / 2.0], mids, [uniq[-1] + last_step / 2.0]])


def _median_step(centres: np.ndarray) -> float:
    uniq = np.unique(np.asarray(centres, dtype="float64"))
    return float(np.median(np.diff(uniq))) if uniq.size > 1 else np.nan


def build_grid_cells(
    latitudes: Any,
    longitudes: Any,
    *,
    crs: str = "EPSG:4326",
) -> gpd.GeoDataFrame:
    """Build cell polygons from unique grid-centre coordinates (lat/lon order kept).

    Returns cells sorted by (latitude, longitude) with ``cell_id`` =
    ``lat_<lat>_lon_<lon>`` and spacing columns.  Duplicate centres are an
    error (a Silver grid must be a regular centre set per source/state).
    """
    lats = np.asarray(latitudes, dtype="float64").reshape(-1)
    lons = np.asarray(longitudes, dtype="float64").reshape(-1)
    if lats.size != lons.size:
        raise ProcessingError("latitude/longitude centre arrays differ in length")
    pairs = pd.DataFrame({"latitude": lats, "longitude": lons})
    if pairs.duplicated().any():
        raise ProcessingError("Duplicate (latitude, longitude) grid centres supplied")
    lat_edges = _edges(lats, "latitude")
    lon_edges = _edges(lons, "longitude")
    lat_index = {v: i for i, v in enumerate(np.unique(lats))}
    lon_index = {v: i for i, v in enumerate(np.unique(lons))}
    geoms: list[Polygon] = []
    for lat, lon in zip(lats, lons):
        i, j = lat_index[lat], lon_index[lon]
        geoms.append(Polygon([
            (lon_edges[j], lat_edges[i]), (lon_edges[j + 1], lat_edges[i]),
            (lon_edges[j + 1], lat_edges[i + 1]), (lon_edges[j], lat_edges[i + 1]),
        ]))
    cells = gpd.GeoDataFrame(
        {
            "cell_id": [f"lat_{lat}_lon_{lon}" for lat, lon in zip(lats, lons)],
            "latitude": lats,
            "longitude": lons,
            "grid_lat_spacing_deg": _median_step(lats),
            "grid_lon_spacing_deg": _median_step(lons),
        },
        geometry=geoms, crs=crs,
    )
    return cells.sort_values(["latitude", "longitude"]).reset_index(drop=True)


def grid_cells_from_frame(
    df: pd.DataFrame,
    *,
    group_keys: tuple[str, ...] = ("source", "model", "state_code"),
) -> dict[tuple[Any, ...], gpd.GeoDataFrame]:
    """Group a Silver frame's unique centres into one cell frame per grid."""
    missing = [c for c in (*group_keys, "latitude", "longitude") if c not in df.columns]
    if missing:
        raise ProcessingError(f"Silver frame lacks columns for grid cells: {missing}")
    out: dict[tuple[Any, ...], gpd.GeoDataFrame] = {}
    for key, grp in df.groupby(list(group_keys), dropna=False, sort=True):
        key_tuple = key if isinstance(key, tuple) else (key,)
        centres = grp[["latitude", "longitude"]].drop_duplicates()
        out[key_tuple] = build_grid_cells(centres["latitude"], centres["longitude"])
    return out


def compute_weights(
    boundaries: gpd.GeoDataFrame,
    cells: gpd.GeoDataFrame,
    *,
    geo_level: str,
    area_crs: str = AREA_CRS,
    boundary_version: str = "unversioned",
    fallback_below_coverage: float = 0.0,
    nearest_fallback: bool = True,
    nearest_max_distance_km: float | None = None,
) -> pd.DataFrame:
    """Intersect grid cells with boundaries and return the weight table.

    ``boundaries`` canonical columns come from
    :mod:`india_weather.geospatial.boundaries`.  One row per
    (geo, cell) intersection plus at most one ``nearest`` fallback row per
    uncovered geo.
    """
    if geo_level not in ("district", "state"):
        raise ProcessingError(f"geo_level must be 'district' or 'state', got {geo_level!r}")
    if boundaries.empty or cells.empty:
        raise ProcessingError("compute_weights requires non-empty boundaries and cells")

    bnd = boundaries.to_crs(area_crs).copy()
    bnd["geo_area_km2"] = bnd.geometry.area / 1e6
    cell_proj = cells.to_crs(area_crs).copy()
    cell_proj["cell_area_km2"] = cell_proj.geometry.area / 1e6

    intersections = gpd.overlay(
        cell_proj[["cell_id", "latitude", "longitude", "cell_area_km2",
                   "grid_lat_spacing_deg", "grid_lon_spacing_deg", "geometry"]],
        bnd[["geo_id", "geo_name", "state_id", "state_code", "state_name", "geometry"]],
        how="intersection", keep_geom_type=False,
    )
    frames: list[pd.DataFrame] = []
    if not intersections.empty:
        inter = intersections[intersections.geometry.area > 0].copy()
        inter["intersection_area_km2"] = inter.geometry.area / 1e6
        inter["agg_method"] = "area_weighted"
        inter["is_fallback"] = False
        inter["nearest_distance_km"] = np.nan
        frames.append(inter.drop(columns=["geometry"]))

    covered_area = (
        frames[0].groupby("geo_id")["intersection_area_km2"].sum()
        if frames else pd.Series(dtype="float64")
    )
    rows: list[pd.DataFrame] = []
    if frames:
        rows.append(frames[0])

    for _, geo in bnd.iterrows():
        geo_id = str(geo["geo_id"])
        geo_area = float(geo["geo_area_km2"])
        covered = float(covered_area.get(geo_id, 0.0))
        coverage = covered / geo_area if geo_area > 0 else 0.0
        if coverage > fallback_below_coverage and covered > 0:
            continue
        if coverage > 0:
            # Intersecting but below threshold: keep area weights, flag downstream.
            continue
        if not nearest_fallback:
            log.warning("%s %s: no grid intersection and nearest fallback disabled",
                        geo_level, geo_id)
            continue
        rep = geo.geometry.representative_point()
        distances = cell_proj.geometry.centroid.distance(rep) / 1000.0  # km
        nearest_idx = int(distances.idxmin())
        dist_km = float(distances.loc[nearest_idx])
        if nearest_max_distance_km is not None and dist_km > nearest_max_distance_km:
            log.warning("%s %s: nearest cell %.1f km exceeds %.1f km budget; no fallback",
                        geo_level, geo_id, dist_km, nearest_max_distance_km)
            continue
        cell = cell_proj.loc[nearest_idx]
        rows.append(pd.DataFrame([{
            "geo_id": geo_id, "geo_name": geo["geo_name"],
            "state_id": geo["state_id"], "state_code": geo["state_code"],
            "state_name": geo["state_name"],
            "cell_id": cell["cell_id"], "latitude": cell["latitude"],
            "longitude": cell["longitude"],
            "grid_lat_spacing_deg": cell["grid_lat_spacing_deg"],
            "grid_lon_spacing_deg": cell["grid_lon_spacing_deg"],
            "cell_area_km2": float(cell["cell_area_km2"]),
            "intersection_area_km2": 0.0,
            "agg_method": "nearest", "is_fallback": True,
            "nearest_distance_km": dist_km,
        }]))

    if not rows:
        raise ProcessingError(
            f"No {geo_level} weight rows computed (no intersections and no fallback)"
        )
    weights = pd.concat(rows, ignore_index=True)
    geo_areas = bnd.set_index("geo_id")["geo_area_km2"]
    weights["geo_area_km2"] = weights["geo_id"].map(geo_areas).astype(float)
    weights["weight_fraction_of_geo"] = (
        weights["intersection_area_km2"] / weights["geo_area_km2"]
    )
    weights.loc[weights["is_fallback"], "weight_fraction_of_geo"] = 0.0
    weights["coverage_fraction"] = weights.groupby("geo_id")["weight_fraction_of_geo"].transform("sum")
    weights["weight_normalized"] = 0.0
    denom = weights.groupby("geo_id")["intersection_area_km2"].transform("sum")
    area_rows = (~weights["is_fallback"]) & (denom > 0)
    weights.loc[area_rows, "weight_normalized"] = (
        weights.loc[area_rows, "intersection_area_km2"] / denom.loc[area_rows]
    )
    fb = weights["is_fallback"]
    weights.loc[fb, "weight_normalized"] = 1.0
    weights["geo_level"] = geo_level
    weights["boundary_version"] = str(boundary_version)
    weights["area_crs"] = str(area_crs)
    weights["agg_methodology"] = np.where(
        weights["is_fallback"], AGG_METHODOLOGY_NEAREST, AGG_METHODOLOGY_AREA
    )
    weights["smaller_than_cell"] = (
        weights["geo_area_km2"] < weights["cell_area_km2"]
    )
    cols = [
        "geo_level", "geo_id", "geo_name", "state_id", "state_code", "state_name",
        "cell_id", "latitude", "longitude", "intersection_area_km2", "geo_area_km2",
        "cell_area_km2", "coverage_fraction", "weight_fraction_of_geo",
        "weight_normalized", "agg_method", "agg_methodology", "is_fallback",
        "nearest_distance_km", "smaller_than_cell", "grid_lat_spacing_deg",
        "grid_lon_spacing_deg", "boundary_version", "area_crs",
    ]
    return weights[cols].sort_values(["geo_id", "latitude", "longitude"]).reset_index(drop=True)
