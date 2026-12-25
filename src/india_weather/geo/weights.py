"""Deterministic equal-area grid-cell intersection weights."""
from __future__ import annotations
import json
from pathlib import Path
from typing import Any
import numpy as np
from shapely.geometry import box
from india_weather.utils.exceptions import GeoError

def _edges(values):
    values=np.asarray(values,dtype=float)
    if values.ndim!=1 or len(values)<1: raise GeoError("Grid coordinates must be non-empty 1-D arrays")
    if len(values)==1: return np.array([values[0]-0.125,values[0]+0.125])
    mids=(values[:-1]+values[1:])/2
    return np.concatenate(([values[0]-(mids[0]-values[0])],mids,[values[-1]+(values[-1]-mids[-1])]))

def build_area_weights(*, grid_lats, grid_lons, geometries, area_crs: str):
    """Return serializable geometry->cell weights; cells are row-major lat/lon."""
    try:
        import geopandas as gpd
        lats=np.asarray(grid_lats,dtype=float); lons=np.asarray(grid_lons,dtype=float)
        lat_edges=_edges(lats); lon_edges=_edges(lons)
        geoms=geometries.to_crs("EPSG:4326") if geometries.crs is None or geometries.crs.to_string()!="EPSG:4326" else geometries
        projected=geoms.to_crs(area_crs)
        cells=[]
        for iy in range(len(lats)):
            for ix in range(len(lons)):
                cells.append((iy*len(lons)+ix,box(min(lon_edges[ix],lon_edges[ix+1]),min(lat_edges[iy],lat_edges[iy+1]),max(lon_edges[ix],lon_edges[ix+1]),max(lat_edges[iy],lat_edges[iy+1]))))
        cell_gdf=gpd.GeoDataFrame({"cell_index":[c[0] for c in cells]},geometry=[c[1] for c in cells],crs="EPSG:4326").to_crs(area_crs)
        result={"schema_version":1,"area_crs":area_crs,"grid_lats":lats.tolist(),"grid_lons":lons.tolist(),"geometries":{}}
        for _, region in projected.iterrows():
            geom=region.geometry
            if geom is None or geom.is_empty: continue
            minx,miny,maxx,maxy=geom.bounds
            subset=cell_gdf[cell_gdf.geometry.intersects(box(minx,miny,maxx,maxy))]
            overlaps=[]
            for _,cell in subset.iterrows():
                area=geom.intersection(cell.geometry).area
                if area>0: overlaps.append((int(cell.cell_index),float(area)))
            method="area_weighted"
            if not overlaps:
                center=geom.centroid
                distances=cell_gdf.geometry.centroid.distance(center)
                overlaps=[(int(cell_gdf.iloc[int(distances.argmin())].cell_index),1.0)]
                method="nearest"
            total=sum(a for _,a in overlaps)
            result["geometries"][str(region.geo_id)]={
                "geo_id":str(region.geo_id),"geo_name":str(region.geo_name),
                "state_code":str(region.state_code),"state_name":str(region.state_name),
                "weights":[{"cell_index":i,"weight":a/total} for i,a in overlaps],
                "source_cell_count":len(overlaps),"agg_method":method,
                "coverage_fraction":min(1.0,total/max(geom.area,1.0)) if method=="area_weighted" else 0.0
            }
        if not result["geometries"]: raise GeoError("No usable region/grid intersections were created")
        return result
    except GeoError: raise
    except Exception as exc: raise GeoError(f"Could not build area weights: {exc}") from exc

def save_weights(weights: Any, path: str | Path) -> None:
    p=Path(path); p.parent.mkdir(parents=True,exist_ok=True)
    tmp=p.with_suffix(p.suffix+".part"); tmp.write_text(json.dumps(weights,sort_keys=True),encoding="utf-8"); tmp.replace(p)

def load_weights(path: str | Path) -> Any:
    p=Path(path)
    if not p.exists(): raise GeoError(f"Weights artifact not found: {p}")
    try: return json.loads(p.read_text(encoding="utf-8"))
    except Exception as exc: raise GeoError(f"Invalid weights artifact {p}: {exc}") from exc
