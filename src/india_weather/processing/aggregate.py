"""Area-weighted gridded weather aggregation to district and state tables."""
from __future__ import annotations
from typing import Any
import numpy as np
import pandas as pd
from india_weather.utils.exceptions import ProcessingError

SCALARS=["t2m_c","td2m_c","rh_pct","gust_ms","precip_mm","ssrd_wm2","tcc_pct","msl_hpa"]
VECTORS=["u10_ms","v10_ms","u100_ms","v100_ms"]

def aggregate_to_districts(*, grid: Any, weights: Any, metadata: dict[str,Any] | None=None):
    return aggregate_to_regions(grid=grid,weights=weights,metadata=metadata,geo_type="district")

def aggregate_to_states(*, grid: Any=None, weights: Any=None, district_rows: Any=None,
                        state_boundaries: Any=None, metadata: dict[str,Any] | None=None):
    if weights is None: raise ProcessingError("State aggregation requires state geometry weights; pass grid and weights")
    return aggregate_to_regions(grid=grid,weights=weights,metadata=metadata,geo_type="state")

def aggregate_to_regions(*, grid: pd.DataFrame, weights: dict, metadata: dict|None=None, geo_type: str):
    if grid is None or grid.empty: raise ProcessingError("Cannot aggregate an empty grid table")
    if "cell_index" not in grid:
        coords=grid[["lat","lon"]].drop_duplicates().sort_values(["lat","lon"],ascending=[False,True]).reset_index(drop=True)
        coords["cell_index"]=np.arange(len(coords))
        grid=grid.merge(coords,on=["lat","lon"],how="left")
    # Grid rows must use the same coordinate ordering as the weight artifact.
    glats=weights.get("grid_lats"); glons=weights.get("grid_lons")
    if glats is not None and glons is not None:
        expected=[(float(y),float(x)) for y in glats for x in glons]
        index={coord:i for i,coord in enumerate(expected)}
        grid=grid.copy(); grid["cell_index"]=[index.get((float(y),float(x))) for y,x in zip(grid.lat,grid.lon)]
    rows=[]
    group_cols=[c for c in ["source","product","run_time_utc","valid_time_utc","version","lead_hours","ingested_at_utc"] if c in grid.columns]
    for geo_id, region in weights["geometries"].items():
        w=pd.DataFrame(region["weights"])
        part=grid.merge(w,on="cell_index",how="inner")
        if part.empty: continue
        for key,g in part.groupby(group_cols,dropna=False,sort=False):
            if not isinstance(key,tuple): key=(key,)
            rec=dict(zip(group_cols,key))
            for col in SCALARS:
                if col in g:
                    valid=g[col].notna()
                    rec[col]=float(np.average(g.loc[valid,col],weights=g.loc[valid,"weight"])) if valid.any() else np.nan
            for col in VECTORS:
                if col in g:
                    valid=g[col].notna()
                    rec[col]=float(np.average(g.loc[valid,col],weights=g.loc[valid,"weight"])) if valid.any() else np.nan
            if pd.notna(rec.get("u10_ms")) and pd.notna(rec.get("v10_ms")):
                rec["wind10m_ms"]=float(np.hypot(rec["u10_ms"],rec["v10_ms"]))
                rec["wind10m_dir_deg"]=float((270-np.degrees(np.arctan2(rec["v10_ms"],rec["u10_ms"])))%360)
            if pd.notna(rec.get("u100_ms")) and pd.notna(rec.get("v100_ms")):
                rec["wind100m_ms"]=float(np.hypot(rec["u100_ms"],rec["v100_ms"]))
            rec.update({"geo_type":geo_type,"geo_id":region["geo_id"],"geo_name":region["geo_name"],
                        "state_code":region["state_code"],"state_name":region["state_name"],
                        "source_cell_count":int(g["cell_index"].nunique()),"agg_method":region["agg_method"],
                        "coverage_fraction":region.get("coverage_fraction",0.0),
                        "qc_flags":[] if region["agg_method"]=="area_weighted" else ["nearest_fallback"]})
            if metadata: rec.update(metadata)
            rows.append(rec)
    if not rows: raise ProcessingError(f"No {geo_type} aggregates were produced; check grid/weights alignment")
    return pd.DataFrame(rows)
