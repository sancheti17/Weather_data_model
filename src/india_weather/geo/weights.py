"""Versioned equal-area grid-cell intersection weights."""
from __future__ import annotations
import json
from pathlib import Path
import numpy as np
from shapely.geometry import box
from india_weather.utils.exceptions import GeoError

def _edges(values):
    a=np.asarray(values,dtype=float)
    if a.ndim!=1 or not len(a): raise GeoError("Grid coordinate vector is empty")
    if len(a)==1: return np.array([a[0]-.125,a[0]+.125])
    m=(a[:-1]+a[1:])/2
    return np.r_[a[0]-(m[0]-a[0]),m,a[-1]+(a[-1]-m[-1])]

def build_area_weights(*,grid_lats,grid_lons,geometries,area_crs):
    try:
        import geopandas as gpd
        ys=np.asarray(grid_lats,float); xs=np.asarray(grid_lons,float)
        ye,xe=_edges(ys),_edges(xs)
        regions=geometries.to_crs(area_crs)
        cells=[(iy*len(xs)+ix,box(min(xe[ix],xe[ix+1]),min(ye[iy],ye[iy+1]),max(xe[ix],xe[ix+1]),max(ye[iy],ye[iy+1]))) for iy in range(len(ys)) for ix in range(len(xs))]
        cg=gpd.GeoDataFrame({"cell_index":[i for i,_ in cells]},geometry=[g for _,g in cells],crs="EPSG:4326").to_crs(area_crs)
        out={"schema_version":1,"area_crs":area_crs,"grid_lats":ys.tolist(),"grid_lons":xs.tolist(),"geometries":{}}
        for _,r in regions.iterrows():
            geom=r.geometry
            candidates=cg[cg.geometry.intersects(box(*geom.bounds))]
            overlaps=[(int(c.cell_index),float(geom.intersection(c.geometry).area)) for _,c in candidates.iterrows()]
            overlaps=[p for p in overlaps if p[1]>0]
            method="area_weighted"
            if not overlaps:
                if cg.empty: raise GeoError("No grid cells available for nearest fallback")
                distances=cg.geometry.centroid.distance(geom.centroid)
                overlaps=[(int(cg.iloc[int(distances.argmin())].cell_index),1.0)]; method="nearest"
            total=sum(a for _,a in overlaps)
            out["geometries"][str(r.geo_id)]={"geo_id":str(r.geo_id),"geo_name":str(r.geo_name),"state_code":str(r.state_code),"state_name":str(r.state_name),"weights":[{"cell_index":i,"weight":a/total} for i,a in overlaps],"source_cell_count":len(overlaps),"agg_method":method,"coverage_fraction":min(1.0,total/max(geom.area,1.0)) if method=="area_weighted" else 0.0}
        return out
    except GeoError: raise
    except Exception as exc: raise GeoError(f"Area-weight generation failed: {exc}") from exc

def save_weights(weights,path):
    p=Path(path); p.parent.mkdir(parents=True,exist_ok=True); tmp=p.with_suffix(p.suffix+".part")
    tmp.write_text(json.dumps(weights,sort_keys=True),encoding="utf-8"); tmp.replace(p)

def load_weights(path):
    p=Path(path)
    if not p.exists(): raise GeoError(f"Weights artifact not found: {p}")
    try: return json.loads(p.read_text(encoding="utf-8"))
    except Exception as exc: raise GeoError(f"Invalid weights artifact: {exc}") from exc
