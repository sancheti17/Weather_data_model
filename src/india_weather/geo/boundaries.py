"""Load versioned LGD/DataMeet district and state boundaries."""
from __future__ import annotations
from pathlib import Path
from typing import Any, Mapping
import geopandas as gpd
from india_weather.utils.exceptions import GeoError

def _read(path: str | Path, states: list[Mapping[str,Any]], cfg: Mapping[str,Any], kind: str):
    p=Path(path)
    if not p.exists(): raise GeoError(f"{kind} boundary file not found: {p}. Download the licensed GeoJSON and record its source/version.")
    try: frame=gpd.read_file(p)
    except Exception as exc: raise GeoError(f"Cannot read {kind} boundaries {p}: {exc}") from exc
    if frame.empty or frame.crs is None: raise GeoError(f"{kind} boundaries are empty or have no CRS: {p}")
    frame=frame.to_crs("EPSG:4326")
    id_field=cfg.get("id_field" if kind=="district" else "state_id_field")
    name_field=cfg.get("name_field" if kind=="district" else "state_name_field")
    state_field=cfg.get("state_id_field")
    state_name_field=cfg.get("state_name_field")
    candidates={str(c).lower():c for c in frame.columns}
    def resolve(value, options):
        if value and value in frame.columns: return value
        for option in options:
            if option.lower() in candidates: return candidates[option.lower()]
        raise GeoError(f"Cannot find {kind} field {value!r}; available columns: {list(frame.columns)}")
    id_col=resolve(id_field,["district_lgd_code","dtcode","district_code","lgd_district_code","state_lgd_code","stcode","state_code"])
    name_col=resolve(name_field,["district_name","district","dtname","state_name","state"])
    wanted={str(s.get("lgd_state_code") or s.get("code")).strip().lower():s for s in states}
    if kind=="district":
        st_col=resolve(state_field,["state_lgd_code","stcode","state_code","state_lgd","statecode"])
        frame["_state_key"]=frame[st_col].astype(str).str.replace(r"\.0$","",regex=True).str.lower()
        frame=frame[frame["_state_key"].isin(wanted)]
    else:
        keys={str(s.get("lgd_state_code") or s.get("code")).strip().lower() for s in states}
        frame["_state_key"]=frame[id_col].astype(str).str.replace(r"\.0$","",regex=True).str.lower()
        frame=frame[frame["_state_key"].isin(keys)]
    if frame.empty: raise GeoError(f"No {kind} polygons matched configured states; check LGD codes and source schema")
    frame=frame[frame.geometry.notna() & ~frame.geometry.is_empty].copy()
    frame["geo_id"]=frame[id_col].astype(str).str.replace(r"\.0$","",regex=True)
    frame["geo_name"]=frame[name_col].astype(str)
    if kind=="district":
        frame["state_code"]=frame["_state_key"].map(lambda k:str(wanted[k].get("code")))
        frame["state_name"]=frame["_state_key"].map(lambda k:str(wanted[k].get("name")))
    else:
        frame["state_code"]=frame["geo_id"].map(lambda k: next((str(s["code"]) for s in states if str(s.get("lgd_state_code") or s.get("code"))==k),k))
        frame["state_name"]=frame["geo_name"]
    frame["boundary_source"]=cfg.get("source","user_supplied")
    frame["boundary_file"]=str(p)
    return frame[["geo_id","geo_name","state_code","state_name","boundary_source","boundary_file","geometry"]].reset_index(drop=True)

def load_district_boundaries(boundary_file: str | Path, *, states: list[Mapping[str,Any]], geo_config: Mapping[str,Any]):
    return _read(boundary_file,states,geo_config,"district")

def load_state_boundaries(boundary_file: str | Path, *, states: list[Mapping[str,Any]], geo_config: Mapping[str,Any]):
    return _read(boundary_file,states,geo_config,"state")
