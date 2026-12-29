"""Load and normalize district/state boundaries (GeoJSON / GeoPackage).

Canonical boundary columns used across the geospatial layer:

    geo_id       district LGD code (district level) or state LGD code (state)
    geo_name     district / state name
    state_id     state LGD code
    state_code   MH | GA | SK (derived from LGD id or name when absent)
    state_name   state name
    geometry     Polygon/MultiPolygon in the source CRS (EPSG:4326 expected)
    boundary_version / boundary_source  provenance recorded on every output row

Invalid geometries are repaired with ``buffer(0)`` (documented, deterministic)
and the repair is counted in the returned frame's ``attrs``.  Missing IDs,
duplicate IDs and empty geometries are hard errors: silently dropping a
district would corrupt district coverage validation downstream.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import geopandas as gpd
import pandas as pd
from shapely.geometry import MultiPolygon, Polygon

from india_weather.utils.exceptions import ProcessingError
from india_weather.utils.logging import get_logger

log = get_logger(__name__)

# LGD state codes for the in-scope states (config/settings.yaml scope.states).
STATE_LGD_TO_CODE: dict[str, str] = {"27": "MH", "30": "GA", "11": "SK"}
STATE_NAME_TO_CODE: dict[str, str] = {
    "maharashtra": "MH", "goa": "GA", "sikkim": "SK",
}

_ID_ALIASES = ("district_lgd_code", "lgd_id", "district_id", "dt_code", "boundary_id", "id", "code")
_NAME_ALIASES = ("district_name", "district", "name", "dt_name")
_STATE_ID_ALIASES = ("state_lgd_code", "state_id", "st_code", "lgd_state_code", "state_code")
_STATE_NAME_ALIASES = ("state_name", "state", "st_name")
_STATE_CODE_ALIASES = ("state_code", "st_code_iso", "state_abbr")

DEFAULT_CRS = "EPSG:4326"
AREA_CRS = "EPSG:7755"  # India equal-area (Lambert Azimuthal Equal Area)


def _pick(columns: list[str], aliases: tuple[str, ...]) -> str | None:
    lower = {c.lower(): c for c in columns}
    for alias in aliases:
        if alias in lower:
            return lower[alias]
    return None


def _state_code(state_id: Any, state_name: Any, state_code: Any) -> str:
    if state_code is not None and pd.notna(state_code) and str(state_code).strip():
        return str(state_code).strip().upper()
    if state_id is not None and pd.notna(state_id):
        code = STATE_LGD_TO_CODE.get(str(state_id).strip().lstrip("0") or "0")
        if code:
            return code
        code = STATE_LGD_TO_CODE.get(str(state_id).strip())
        if code:
            return code
    if state_name is not None and pd.notna(state_name):
        return STATE_NAME_TO_CODE.get(str(state_name).strip().lower(), "")
    return ""


def load_boundaries(
    path: str | Path,
    *,
    level: str = "district",
    boundary_version: str = "unversioned",
    boundary_source: str = "",
) -> gpd.GeoDataFrame:
    """Load a GeoJSON/GeoPackage boundary file into canonical columns."""
    path = Path(path)
    if not path.is_file():
        raise ProcessingError(f"Boundary file not found: {path}")
    try:
        raw = gpd.read_file(path)
    except Exception as exc:
        raise ProcessingError(f"Failed to read boundary file {path}: {exc}") from exc
    if raw.geometry.name not in raw.columns or raw.empty:
        raise ProcessingError(f"Boundary file {path} has no features/geometry")
    if raw.crs is None:
        raise ProcessingError(f"Boundary file {path} has no CRS; expected EPSG:4326")
    raw = raw.to_crs(DEFAULT_CRS)

    cols = list(raw.columns)
    id_col = _pick(cols, _ID_ALIASES)
    name_col = _pick(cols, _NAME_ALIASES)
    state_id_col = _pick(cols, _STATE_ID_ALIASES)
    state_name_col = _pick(cols, _STATE_NAME_ALIASES)
    state_code_col = _pick(cols, _STATE_CODE_ALIASES)
    if level == "state":
        # State file: its own id/name doubles as the state id/name.
        id_col = id_col or state_id_col
        name_col = name_col or state_name_col
    if id_col is None or name_col is None:
        raise ProcessingError(
            f"Boundary file {path} lacks id/name fields (found {cols}); "
            "expected district_lgd_code/district_name (or state equivalents)"
        )

    out = gpd.GeoDataFrame(index=raw.index, geometry=gpd.GeoSeries(raw.geometry.values, index=raw.index))
    out["geo_id"] = raw[id_col].astype(str).str.strip()
    out["geo_name"] = raw[name_col].astype(str).str.strip()
    out["state_id"] = (
        raw[state_id_col].astype(str).str.strip() if state_id_col
        else (out["geo_id"] if level == "state" else "")
    )
    out["state_name"] = (
        raw[state_name_col].astype(str).str.strip() if state_name_col
        else (out["geo_name"] if level == "state" else "")
    )
    raw_codes = raw[state_code_col] if state_code_col else pd.Series([None] * len(raw))
    out["state_code"] = [
        _state_code(sid, sname, scode)
        for sid, sname, scode in zip(out["state_id"], out["state_name"], raw_codes)
    ]
    out["geometry"] = raw.geometry.values
    out["boundary_version"] = str(boundary_version)
    out["boundary_source"] = str(boundary_source or path.name)
    out = out.set_geometry("geometry")

    # Repair invalid geometries deterministically; repair count in attrs.
    invalid = ~out.geometry.is_valid
    n_repaired = int(invalid.sum())
    if n_repaired:
        out.loc[invalid, "geometry"] = out.loc[invalid].geometry.buffer(0)
        log.warning("Repaired %d invalid boundary geometries in %s", n_repaired, path)
    out.attrs["invalid_geometries_repaired"] = n_repaired

    out = out[out.geometry.notna() & ~out.geometry.is_empty]
    out = out[out.geometry.geom_type.isin(["Polygon", "MultiPolygon"])]
    if out.empty:
        raise ProcessingError(f"Boundary file {path} has no polygon features after cleaning")
    duplicated = out["geo_id"].duplicated()
    if duplicated.any():
        bad = sorted(out.loc[duplicated, "geo_id"].unique())
        raise ProcessingError(f"Duplicate boundary geo_id values in {path}: {bad[:10]}")
    if (out["geo_id"] == "").any() or (out["geo_name"] == "").any():
        raise ProcessingError(f"Boundary file {path} has blank geo_id/geo_name values")
    return out.reset_index(drop=True)


def dissolve_states(districts: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
    """Derive state boundaries by unioning their districts (guaranteed partition)."""
    if districts.empty:
        raise ProcessingError("Cannot dissolve states from an empty district frame")
    grouped = districts.dissolve(
        by="state_id", as_index=False,
        aggfunc=lambda s: s.iloc[0],
    )
    states = gpd.GeoDataFrame(index=grouped.index, geometry=grouped.geometry)
    states["geo_id"] = grouped["state_id"].astype(str)
    states["geo_name"] = grouped["state_name"].astype(str)
    states["state_id"] = grouped["state_id"].astype(str)
    states["state_code"] = grouped["state_code"].astype(str)
    states["state_name"] = grouped["state_name"].astype(str)
    states["geometry"] = grouped.geometry.values
    states["boundary_version"] = grouped["boundary_version"].astype(str).values
    states["boundary_source"] = grouped["boundary_source"].astype(str).values
    return states.set_geometry("geometry").reset_index(drop=True)


def load_boundaries_pair(
    district_path: str | Path,
    state_path: str | Path | None = None,
    *,
    boundary_version: str = "unversioned",
    boundary_source: str = "",
) -> tuple[gpd.GeoDataFrame, gpd.GeoDataFrame]:
    """Load districts plus states (dissolved from districts when no state file)."""
    districts = load_boundaries(
        district_path, level="district",
        boundary_version=boundary_version, boundary_source=boundary_source,
    )
    if state_path:
        states = load_boundaries(
            state_path, level="state",
            boundary_version=boundary_version, boundary_source=boundary_source,
        )
    else:
        states = dissolve_states(districts)
    return districts, states


def filter_states(
    boundaries: gpd.GeoDataFrame, state_codes: list[str] | None
) -> gpd.GeoDataFrame:
    """Keep only rows whose state_code is in ``state_codes`` (all when None/empty)."""
    if not state_codes:
        return boundaries
    wanted = {str(c).strip().upper() for c in state_codes}
    kept = boundaries[boundaries["state_code"].str.upper().isin(wanted)]
    if kept.empty:
        raise ProcessingError(
            f"No boundaries for states {sorted(wanted)}; "
            f"available state_code values: {sorted(boundaries['state_code'].unique())}"
        )
    return kept.reset_index(drop=True)


def boundary_polygons(frame: gpd.GeoDataFrame) -> list[Polygon | MultiPolygon]:
    return list(frame.geometry)
