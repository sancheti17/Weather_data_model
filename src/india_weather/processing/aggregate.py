"""Area-weighted aggregation from grid cells to districts and states."""
import numpy as np
import pandas as pd
from india_weather.utils.exceptions import ProcessingError
SCALARS=["t2m_c","td2m_c","rh_pct","gust_ms","precip_mm","ssrd_wm2","tcc_pct","msl_hpa"]
VECTORS=["u10_ms","v10_ms","u100_ms","v100_ms"]

def aggregate_to_regions(*,grid,weights,geo_type,metadata=None):
    if grid is None or grid.empty: raise ProcessingError("Cannot aggregate an empty grid")
    ys=weights["grid_lats"]; xs=weights["grid_lons"]
    lookup={(float(y),float(x)):i for i,(y,x) in enumerate(( (y,x) for y in ys for x in xs))}
    g=grid.copy()
    g["cell_index"]=[lookup.get((float(y),float(x))) for y,x in zip(g.lat,g.lon)]
    groups=[c for c in ["source","product","run_time_utc","valid_time_utc","version","lead_hours","ingested_at_utc"] if c in g]
    out=[]
    for _,region in weights["geometries"].items():
        w=pd.DataFrame(region["weights"])
        part=g.merge(w,on="cell_index",how="inner")
        if part.empty: continue
        for key,sub in part.groupby(groups,dropna=False,sort=False):
            key=key if isinstance(key,tuple) else (key,)
            row=dict(zip(groups,key))
            for col in SCALARS+VECTORS:
                if col in sub:
                    v=sub[col].notna()
                    row[col]=float(np.average(sub.loc[v,col],weights=sub.loc[v,"weight"])) if v.any() else np.nan
            if pd.notna(row.get("u10_ms")) and pd.notna(row.get("v10_ms")):
                u,v=row["u10_ms"],row["v10_ms"]; row["wind10m_ms"]=float(np.hypot(u,v)); row["wind10m_dir_deg"]=float((270-np.degrees(np.arctan2(v,u)))%360)
            if pd.notna(row.get("u100_ms")) and pd.notna(row.get("v100_ms")): row["wind100m_ms"]=float(np.hypot(row["u100_ms"],row["v100_ms"]))
            row.update({"geo_type":geo_type,"geo_id":region["geo_id"],"geo_name":region["geo_name"],"state_code":region["state_code"],"state_name":region["state_name"],"source_cell_count":int(sub.cell_index.nunique()),"agg_method":region["agg_method"],"coverage_fraction":region.get("coverage_fraction",0),"qc_flags":[] if region["agg_method"]=="area_weighted" else ["nearest_fallback"]})
            if metadata: row.update(metadata)
            out.append(row)
    if not out: raise ProcessingError(f"No {geo_type} aggregates produced; check coordinate alignment")
    return pd.DataFrame(out)

def aggregate_to_districts(*,grid,weights,metadata=None):
    return aggregate_to_regions(grid=grid,weights=weights,geo_type="district",metadata=metadata)
def aggregate_to_states(*,grid=None,weights=None,district_rows=None,state_boundaries=None,metadata=None):
    if weights is None: raise ProcessingError("State geometry weights are required")
    return aggregate_to_regions(grid=grid,weights=weights,geo_type="state",metadata=metadata)
