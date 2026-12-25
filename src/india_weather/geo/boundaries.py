"""Load and filter versioned administrative boundaries for configured states."""
from pathlib import Path
import geopandas as gpd
from india_weather.utils.exceptions import GeoError


def _state_lookup(states):
    lookup = {}
    for state in states:
        for value in (state.get("code"), state.get("lgd_state_code"), state.get("name")):
            if value is not None:
                lookup[str(value).strip().lower().removesuffix(".0")] = state
    return lookup


def _load(path, states, cfg, kind):
    p = Path(path)
    if not p.is_file():
        raise GeoError(f"{kind} boundary file not found: {p}")
    try:
        frame = gpd.read_file(p)
    except Exception as exc:
        raise GeoError(f"Cannot read boundary file {p}: {exc}") from exc
    if frame.empty or frame.crs is None:
        raise GeoError(f"{kind} boundaries are empty or have no CRS")
    frame = frame.to_crs("EPSG:4326")
    lower = {str(c).lower(): c for c in frame.columns}

    def col(config_key, aliases):
        wanted = cfg.get(config_key)
        if wanted in frame.columns:
            return wanted
        for alias in aliases:
            if alias.lower() in lower:
                return lower[alias.lower()]
        raise GeoError(f"Missing {kind} field {wanted!r}; fields={list(frame.columns)}")

    idc = col("id_field" if kind == "district" else "state_id_field",
              ["district_id", "district_lgd_code", "dtcode", "district_code",
               "boundary_id", "state_lgd_code", "stcode", "state_code", "shapeid"])
    namec = col("name_field" if kind == "district" else "state_name_field",
                ["district_name", "dtname", "shapename", "state_name", "state"])
    state_lookup = _state_lookup(states)

    if kind == "district":
        sc = col("state_id_field", ["state_lgd_code", "stcode", "state_code"])
        raw_state = frame[sc].astype(str).str.strip().str.lower().str.replace(r"\.0$", "", regex=True)
        frame["_state"] = raw_state
    else:
        raw_state = frame[idc].astype(str).str.strip().str.lower().str.replace(r"\.0$", "", regex=True)
        frame["_state"] = raw_state

    frame["_state_cfg"] = frame["_state"].map(state_lookup)
    if kind == "state" and frame["_state_cfg"].isna().any():
        # Some boundary products expose a provider ID instead of our configured code;
        # state-name matching is a safe fallback for ADM1 polygons.
        by_name = {_state["name"].strip().lower(): _state for _state in states}
        frame["_state_cfg"] = frame[namec].astype(str).str.strip().str.lower().map(by_name)
    frame = frame[frame["_state_cfg"].notna()].copy()
    frame = frame[frame.geometry.notna() & ~frame.geometry.is_empty].copy()
    if frame.empty:
        raise GeoError(f"No {kind} features match configured state codes/names")

    frame["geo_id"] = frame[idc].astype(str).str.replace(r"\.0$", "", regex=True)
    frame["geo_name"] = frame[namec].astype(str)
    frame["state_code"] = frame["_state_cfg"].map(lambda state: str(state["code"]))
    frame["state_name"] = frame["_state_cfg"].map(lambda state: str(state["name"]))
    frame["boundary_source"] = cfg.get("source", "user_supplied")
    frame["boundary_file"] = str(p)
    return frame[["geo_id", "geo_name", "state_code", "state_name",
                  "boundary_source", "boundary_file", "geometry"]].reset_index(drop=True)


def load_district_boundaries(boundary_file, *, states, geo_config):
    return _load(boundary_file, states, geo_config, "district")


def load_state_boundaries(boundary_file, *, states, geo_config):
    return _load(boundary_file, states, geo_config, "state")
