"""Load and filter versioned LGD/DataMeet district and state boundaries."""
from pathlib import Path
from typing import Any,Mapping
import geopandas as gpd
from india_weather.utils.exceptions import GeoError

def _load(path,states,cfg,kind):
    p=Path(path)
    if not p.is_file(): raise GeoError(f"{kind} boundary file not found: {p}")
    try: frame=gpd.read_file(p)
    except Exception as exc: raise GeoError(f"Cannot read boundary file {p}: {exc}") from exc
    if frame.empty or frame.crs is None: raise GeoError(f"{kind} boundaries are empty or have no CRS")
    frame=frame.to_crs("EPSG:4326")
    lower={str(c).lower():c for c in frame.columns}
    def col(config_key,aliases):
        wanted=cfg.get(config_key)
        if wanted in frame.columns: return wanted
        for a in aliases:
            if a.lower() in lower: return lower[a.lower()]
        raise GeoError(f"Missing {kind} field {wanted!r}; fields={list(frame.columns)}")
    idc=col("id_field" if kind=="district" else "state_id_field",["district_lgd_code","dtcode","district_code","state_lgd_code","stcode","state_code"])
    namec=col("name_field" if kind=="district" else "state_name_field",["district_name","dtname","state_name","state"])
    state_by_id={str(s.get("lgd_state_code") or s["code"]).replace(".0",""):s for s in states}
    if kind=="district":
        sc=col("state_id_field",["state_lgd_code","stcode","state_code"])
        frame["_state"]=frame[sc].astype(str).str.replace(r"\.0$","",regex=True)
        frame=frame[frame["_state"].isin(state_by_id)]
    else:
        frame["_state"]=frame[idc].astype(str).str.replace(r"\.0$","",regex=True)
        frame=frame[frame["_state"].isin(state_by_id)]
    frame=frame[frame.geometry.notna() & ~frame.geometry.is_empty].copy()
    if frame.empty: raise GeoError(f"No {kind} features match configured LGD state codes")
    frame["geo_id"]=frame[idc].astype(str).str.replace(r"\.0$","",regex=True)
    frame["geo_name"]=frame[namec].astype(str)
    frame["state_code"]=frame["_state"].map(lambda x:str(state_by_id[x]["code"]))
    frame["state_name"]=frame["_state"].map(lambda x:str(state_by_id[x]["name"]))
    frame["boundary_source"]=cfg.get("source","user_supplied"); frame["boundary_file"]=str(p)
    return frame[["geo_id","geo_name","state_code","state_name","boundary_source","boundary_file","geometry"]].reset_index(drop=True)

def load_district_boundaries(boundary_file,*,states,geo_config):
    return _load(boundary_file,states,geo_config,"district")
def load_state_boundaries(boundary_file,*,states,geo_config):
    return _load(boundary_file,states,geo_config,"state")
