"""End-to-end local Bronze -> Silver -> Gold weather pipeline."""
from __future__ import annotations
import argparse
import json
from pathlib import Path
from typing import Any
import pandas as pd

from india_weather.config import DEFAULT_CONFIG_PATH, load_settings
from india_weather.geo.boundaries import load_district_boundaries, load_state_boundaries
from india_weather.geo.weights import build_area_weights, save_weights
from india_weather.ingestion.era5_ingestor import ERA5Ingestor
from india_weather.ingestion.gfs_ingestor import GFSIngestor
from india_weather.processing.normalize import normalize_era5, normalize_gfs, finalize_era5_accumulations
from india_weather.processing.aggregate import aggregate_to_districts, aggregate_to_states
from india_weather.processing.selection import select_forecast_latest_as_of, select_reanalysis_best
from india_weather.utils.logging import get_logger, setup_logging

log=get_logger(__name__)

def _write_table(frame: pd.DataFrame, path: Path, fmt: str):
    path.parent.mkdir(parents=True,exist_ok=True)
    tmp=path.with_suffix(path.suffix+".part")
    if fmt=="csv": frame.to_csv(tmp,index=False)
    else: frame.to_parquet(tmp,index=False)
    tmp.replace(path)

def _raw_files(root: Path, suffix: str):
    return sorted(p for p in root.rglob("*"+suffix) if p.is_file() and not p.name.endswith(".part"))

def run(config_path: str | Path=DEFAULT_CONFIG_PATH, *, ingest: bool=True, strict: bool=False) -> dict[str,Any]:
    settings=load_settings(config_path); setup_logging(settings.logging,base_dir=settings.project_root)
    dirs=settings.ensure_directories(); raw=settings.raw_dir; processed=settings.processed_dir
    log.info("Weather pipeline scope: %s; %s to %s",settings.state_codes,settings.start_utc,settings.end_utc)
    if ingest:
        if settings.era5.get("enabled",True):
            era=ERA5Ingestor(settings.era5,raw,settings=settings)
            era.ingest_all(states=settings.states,start_utc=settings.start_utc,end_utc=settings.end_utc)
        if settings.gfs.get("enabled",True):
            gfs=GFSIngestor(settings.gfs,raw)
            gfs.ingest_all(states=settings.states,start_utc=settings.start_utc,end_utc=settings.end_utc,strict=strict)
    # Silver: preserve source, run, valid time, version, native provenance.
    normalized=[]
    for path in _raw_files(raw/"era5",".nc"):
        normalized.append(normalize_era5(path))
    if normalized:
        era_df=pd.concat(normalized,ignore_index=True,sort=False)
        era_df=finalize_era5_accumulations(era_df)
    else: era_df=pd.DataFrame()
    gfs_frames=[]
    for path in _raw_files(raw/"gfs",".grib2"):
        gfs_frames.append(normalize_gfs(path,variables=settings.gfs.get("variables")))
    gfs_df=pd.concat(gfs_frames,ignore_index=True,sort=False) if gfs_frames else pd.DataFrame()
    grid=pd.concat([x for x in [era_df,gfs_df] if not x.empty],ignore_index=True,sort=False) if (not era_df.empty or not gfs_df.empty) else pd.DataFrame()
    if grid.empty: raise RuntimeError("No normalized weather data found. Run ingestion or provide Bronze NetCDF/GRIB2 files.")
    grid["valid_time_utc"]=pd.to_datetime(grid["valid_time_utc"],utc=True)
    grid=grid[(grid.valid_time_utc>=settings.start_utc)&(grid.valid_time_utc<=settings.end_utc)].copy()
    grid=grid.sort_values(["source","product","valid_time_utc","lat","lon"]).reset_index(drop=True)
    silver_path=processed/"silver"/"grid_weather.parquet"
    _write_table(grid,silver_path,"parquet")
    # Gold: weights are generated per distinct source grid; ERA5 and GFS share 0.25° but
    # cropped grids can differ by state. Build separate matrices and aggregate separately.
    geo=settings.section("geography"); proc=settings.section("processing")
    district_path=settings.resolve_path(geo["boundary_file"])
    state_path=settings.resolve_path(geo["state_boundary_file"])
    districts=load_district_boundaries(district_path,states=settings.states,geo_config=geo)
    states=load_state_boundaries(state_path,states=settings.states,geo_config=geo)
    district_parts=[]; state_parts=[]
    for (source,product), source_grid in grid.groupby(["source","product"],dropna=False):
        # weights are keyed by exact grid coordinates, persisted with a source/product key.
        lats=sorted(source_grid.lat.dropna().unique(),reverse=True); lons=sorted(source_grid.lon.dropna().unique())
        dweights=build_area_weights(grid_lats=lats,grid_lons=lons,geometries=districts,area_crs=geo.get("area_crs","EPSG:7755"))
        sweights=build_area_weights(grid_lats=lats,grid_lons=lons,geometries=states,area_crs=geo.get("area_crs","EPSG:7755"))
        save_weights(dweights,processed/"weights"/f"district_{source.lower()}_{product}.json")
        save_weights(sweights,processed/"weights"/f"state_{source.lower()}_{product}.json")
        district_parts.append(aggregate_to_districts(grid=source_grid,weights=dweights))
        state_parts.append(aggregate_to_states(grid=source_grid,weights=sweights))
    district_gold=pd.concat(district_parts,ignore_index=True,sort=False)
    state_gold=pd.concat(state_parts,ignore_index=True,sort=False)
    fmt=proc.get("output",{}).get("format","parquet")
    _write_table(district_gold,processed/"gold"/f"district_weather.{fmt}",fmt)
    _write_table(state_gold,processed/"gold"/f"state_weather.{fmt}",fmt)
    all_gold=pd.concat([district_gold,state_gold],ignore_index=True,sort=False)
    forecast=all_gold[all_gold.product.eq("forecast")]
    reanalysis=all_gold[all_gold.product.eq("reanalysis")]
    asof=pd.Timestamp.now(tz="UTC").isoformat()
    _write_table(select_forecast_latest_as_of(forecast,as_of_utc=asof),processed/"gold"/"forecast_latest_as_of.parquet","parquet")
    _write_table(select_reanalysis_best(reanalysis,prefer=proc.get("reanalysis_selection",{}).get("prefer","era5_final")),processed/"gold"/"reanalysis_best.parquet","parquet")
    report={"status":"success","silver_grid_rows":len(grid),"gold_district_rows":len(district_gold),
            "gold_state_rows":len(state_gold),"sources":sorted(grid.source.dropna().unique().tolist()),
            "start_utc":settings.start_utc.isoformat(),"end_utc":settings.end_utc.isoformat(),
            "outputs":[str(silver_path),str(processed/"gold"/f"district_weather.{fmt}"),str(processed/"gold"/f"state_weather.{fmt}")]}
    (processed/"pipeline_report.json").write_text(json.dumps(report,indent=2,default=str),encoding="utf-8")
    log.info("Pipeline completed: %s",report)
    return report

def main(argv=None):
    parser=argparse.ArgumentParser(description="Run India Weather Bronze/Silver/Gold pipeline")
    parser.add_argument("--config",default=str(DEFAULT_CONFIG_PATH))
    parser.add_argument("--skip-ingest",action="store_true",help="Build Silver/Gold from existing Bronze files")
    parser.add_argument("--strict",action="store_true",help="Fail if GFS forecast files are unavailable")
    args=parser.parse_args(argv)
    run(args.config,ingest=not args.skip_ingest,strict=args.strict)

if __name__=="__main__": main()
