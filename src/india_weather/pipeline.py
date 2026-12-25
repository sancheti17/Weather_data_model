"""End-to-end local Bronze -> Silver -> Gold weather pipeline."""
from __future__ import annotations
import argparse,json
from pathlib import Path
import pandas as pd
from india_weather.config import DEFAULT_CONFIG_PATH,load_settings
from india_weather.geo.boundaries import load_district_boundaries,load_state_boundaries
from india_weather.geo.weights import build_area_weights,save_weights
from india_weather.ingestion.era5_ingestor import ERA5Ingestor
from india_weather.ingestion.gfs_ingestor import GFSIngestor
from india_weather.processing.normalize import normalize_era5,normalize_gfs,finalize_era5_accumulations,interpolate_point_weather
from india_weather.processing.aggregate import aggregate_to_districts,aggregate_to_states
from india_weather.processing.selection import select_forecast_latest_as_of,select_reanalysis_best
from india_weather.utils.logging import get_logger,setup_logging
log=get_logger(__name__)

def _write(frame,path,fmt="parquet"):
    path=Path(path); path.parent.mkdir(parents=True,exist_ok=True); tmp=path.with_suffix(path.suffix+".part")
    frame.to_csv(tmp,index=False) if fmt=="csv" else frame.to_parquet(tmp,index=False)
    tmp.replace(path)

def run(config_path=DEFAULT_CONFIG_PATH,*,ingest=True,strict=False):
    st=load_settings(config_path); setup_logging(st.logging,base_dir=st.project_root); st.ensure_directories()
    if ingest:
        if st.era5.get("enabled",True): ERA5Ingestor(st.era5,st.raw_dir,settings=st).ingest_all(states=st.states,start_utc=st.start_utc,end_utc=st.end_utc)
        if st.gfs.get("enabled",True): GFSIngestor(st.gfs,st.raw_dir).ingest_all(states=st.states,start_utc=st.start_utc,end_utc=st.end_utc,strict=strict)
    raw=st.raw_dir; processed=st.processed_dir
    era=[normalize_era5(p) for p in raw.joinpath("era5").rglob("*.nc")]
    ed=finalize_era5_accumulations(pd.concat(era,ignore_index=True,sort=False)) if era else pd.DataFrame()
    gfs=[normalize_gfs(p,variables=st.gfs.get("variables")) for p in raw.joinpath("gfs").rglob("*.grib2")]
    gd=pd.concat(gfs,ignore_index=True,sort=False) if gfs else pd.DataFrame()
    frames=[x for x in [ed,gd] if not x.empty]
    if not frames: raise RuntimeError("No Bronze files found; ingest data first")
    grid=pd.concat(frames,ignore_index=True,sort=False)
    # State-specific Bronze crops overlap geographically; retain one fact per
    # source/run/valid-hour/grid-cell before building Silver.
    dedup=[c for c in ["source","product","run_time_utc","valid_time_utc","version","lat","lon"] if c in grid]
    grid=grid.drop_duplicates(dedup,keep="last")
    grid["valid_time_utc"]=pd.to_datetime(grid.valid_time_utc,utc=True)
    grid=grid[(grid.valid_time_utc>=st.start_utc)&(grid.valid_time_utc<=st.end_utc)].copy()
    _write(grid,processed/"silver"/"grid_weather.parquet")
    geo=st.section("geography"); dfile=st.resolve_path(geo["boundary_file"]); sfile=st.resolve_path(geo["state_boundary_file"])
    districts=load_district_boundaries(dfile,states=st.states,geo_config=geo); states=load_state_boundaries(sfile,states=st.states,geo_config=geo)
    dg=[]; sg=[]
    for (source,product),part in grid.groupby(["source","product"],dropna=False):
        ys=sorted(part.lat.unique(),reverse=True); xs=sorted(part.lon.unique())
        dw=build_area_weights(grid_lats=ys,grid_lons=xs,geometries=districts,area_crs=geo.get("area_crs","EPSG:7755"))
        sw=build_area_weights(grid_lats=ys,grid_lons=xs,geometries=states,area_crs=geo.get("area_crs","EPSG:7755"))
        save_weights(dw,processed/"weights"/f"district_{source.lower()}_{product}.json"); save_weights(sw,processed/"weights"/f"state_{source.lower()}_{product}.json")
        dg.append(aggregate_to_districts(grid=part,weights=dw)); sg.append(aggregate_to_states(grid=part,weights=sw))
    district=pd.concat(dg,ignore_index=True); state=pd.concat(sg,ignore_index=True)
    fmt=st.section("processing").get("output",{}).get("format","parquet")
    _write(district,processed/"gold"/f"district_weather.{fmt}",fmt); _write(state,processed/"gold"/f"state_weather.{fmt}",fmt)
    gold=pd.concat([district,state],ignore_index=True)
    now=pd.Timestamp.now(tz="UTC").isoformat()
    _write(select_forecast_latest_as_of(gold[gold.product.eq("forecast")],as_of_utc=now),processed/"gold"/"forecast_latest_as_of.parquet")
    _write(select_reanalysis_best(gold[gold.product.eq("reanalysis")],prefer=st.section("processing").get("reanalysis_selection",{}).get("prefer","era5_final")),processed/"gold"/"reanalysis_best.parquet")
    report={"status":"success","silver_grid_rows":len(grid),"gold_district_rows":len(district),"gold_state_rows":len(state),"sources":sorted(grid.source.unique()),"window_start_utc":str(st.start_utc),"window_end_utc":str(st.end_utc)}
    (processed/"pipeline_report.json").write_text(json.dumps(report,indent=2,default=str))
    return report

def query_point(config_path,*,latitude,longitude):
    st=load_settings(config_path); p=st.processed_dir/"silver"/"grid_weather.parquet"
    if not p.exists(): raise RuntimeError("Silver grid file missing; run pipeline first")
    out=interpolate_point_weather(pd.read_parquet(p),latitude=latitude,longitude=longitude)
    target=st.processed_dir/"gold"/f"point_{latitude:.4f}_{longitude:.4f}.parquet"; _write(out,target); return target

def main(argv=None):
    p=argparse.ArgumentParser(); p.add_argument("--config",default=str(DEFAULT_CONFIG_PATH)); p.add_argument("--skip-ingest",action="store_true"); p.add_argument("--strict",action="store_true"); p.add_argument("--point-lat",type=float); p.add_argument("--point-lon",type=float)
    a=p.parse_args(argv)
    if (a.point_lat is None)!=(a.point_lon is None): p.error("Supply both --point-lat and --point-lon")
    print(json.dumps(run(a.config,ingest=not a.skip_ingest,strict=a.strict),indent=2,default=str))
    if a.point_lat is not None: print(query_point(a.config,latitude=a.point_lat,longitude=a.point_lon))
if __name__=="__main__": main()
