"""Canonicalize ERA5 NetCDF and GFS GRIB2 into hourly grid-level Silver records."""
from __future__ import annotations
import json
import re
from pathlib import Path
import numpy as np
import pandas as pd
from india_weather.utils.exceptions import ProcessingError

ERA_NAMES={"2m_temperature":"t2m_k","t2m":"t2m_k","2m_dewpoint_temperature":"td2m_k","d2m":"td2m_k","10m_u_component_of_wind":"u10_ms","u10":"u10_ms","10m_v_component_of_wind":"v10_ms","v10":"v10_ms","100m_u_component_of_wind":"u100_ms","u100":"u100_ms","100m_v_component_of_wind":"v100_ms","v100":"v100_ms","instantaneous_10m_wind_gust":"gust_ms","i10fg":"gust_ms","total_precipitation":"_tp_accum_m","tp":"_tp_accum_m","surface_solar_radiation_downwards":"_ssrd_accum_jm2","ssrd":"_ssrd_accum_jm2","total_cloud_cover":"_tcc_frac","tcc":"_tcc_frac","mean_sea_level_pressure":"_msl_pa","msl":"_msl_pa"}
GFS_NAMES={"2t":"t2m_k","2d":"td2m_k","2r":"rh_pct","10u":"u10_ms","10v":"v10_ms","u":"u100_ms","v":"v100_ms","100u":"u100_ms","100v":"v100_ms","gust":"gust_ms","tp":"precip_mm","sdswrf":"ssrd_wm2","avg_sdswrf":"ssrd_wm2","tcc":"tcc_pct","prmsl":"_msl_pa"}

def _step_range_hours(step_range):
    """Return duration encoded by a GRIB stepRange such as '114-120'."""
    match=re.search(r'(\d+)\s*-\s*(\d+)',str(step_range or ''))
    if not match: return None
    start,end=int(match.group(1)),int(match.group(2))
    return end-start if end>start else None

def _rh(t,td):
    return (100*np.exp((17.625*td)/(243.04+td)-(17.625*t)/(243.04+t))).clip(0,100)
def _derive(r):
    if "t2m_k" in r: r["t2m_c"]=r.pop("t2m_k")-273.15
    if "td2m_k" in r: r["td2m_c"]=r.pop("td2m_k")-273.15
    if "rh_pct" not in r and "t2m_c" in r and "td2m_c" in r: r["rh_pct"]=float(_rh(pd.Series([r["t2m_c"]]),pd.Series([r["td2m_c"]])).iloc[0])
    if "_tcc_frac" in r: r["tcc_pct"]=r.pop("_tcc_frac")*100
    if "_msl_pa" in r: r["msl_hpa"]=r.pop("_msl_pa")/100
    if "u10_ms" in r and "v10_ms" in r:
        u,v=r["u10_ms"],r["v10_ms"]; r["wind10m_ms"]=float(np.hypot(u,v)); r["wind10m_dir_deg"]=float((270-np.degrees(np.arctan2(v,u)))%360)
    if "u100_ms" in r and "v100_ms" in r: r["wind100m_ms"]=float(np.hypot(r["u100_ms"],r["v100_ms"]))
    return r

def normalize_era5(raw_path):
    import xarray as xr
    p=Path(raw_path)
    try: ds=xr.open_dataset(p)
    except Exception as exc: raise ProcessingError(f"Cannot open ERA5 {p}: {exc}") from exc
    try:
        rename={}
        for c in list(ds.coords)+list(ds.dims):
            if str(c).lower() in ("time","valid_time"): rename[c]="valid_time_utc"
            elif str(c).lower() in ("latitude","lat"): rename[c]="latitude"
            elif str(c).lower() in ("longitude","lon"): rename[c]="longitude"
        ds=ds.rename({k:v for k,v in rename.items() if k!=v})
        ds=ds.rename({k:v for k,v in ERA_NAMES.items() if k in ds.data_vars})
        if not {"valid_time_utc","latitude","longitude"}.issubset(ds.coords): raise ProcessingError(f"ERA5 missing time/lat/lon coordinates: {p}")
        df=ds.to_dataframe().reset_index()
    finally: ds.close()
    df=df.rename(columns={"latitude":"lat","longitude":"lon"})
    df["valid_time_utc"]=pd.to_datetime(df.valid_time_utc,utc=True)
    meta_path=p.with_suffix(".meta.json"); meta={}
    if meta_path.exists():
        try: meta=json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception: meta={}
    df["source"]="ERA5"; df["product"]="reanalysis"; df["run_time_utc"]=pd.NaT; df["lead_hours"]=pd.NA
    df["version"]=meta.get("version","unknown"); df["ingested_at_utc"]=pd.to_datetime(meta.get("acquisition_time_utc") or meta.get("retrieved_at_utc"),utc=True)
    df["state_code"]=(meta.get("state") or {}).get("code"); df["qc_flags"]=[[] for _ in range(len(df))]
    if "t2m_k" in df: df["t2m_c"]=df.t2m_k-273.15
    if "td2m_k" in df: df["td2m_c"]=df.td2m_k-273.15
    if {"t2m_c","td2m_c"}.issubset(df): df["rh_pct"]=_rh(df.t2m_c,df.td2m_c)
    if "_tcc_frac" in df: df["tcc_pct"]=df["_tcc_frac"]*100
    if "_msl_pa" in df: df["msl_hpa"]=df["_msl_pa"]/100
    if {"u10_ms","v10_ms"}.issubset(df):
        df["wind10m_ms"]=np.hypot(df.u10_ms,df.v10_ms); df["wind10m_dir_deg"]=(270-np.degrees(np.arctan2(df.v10_ms,df.u10_ms)))%360
    if {"u100_ms","v100_ms"}.issubset(df): df["wind100m_ms"]=np.hypot(df.u100_ms,df.v100_ms)
    return df

def finalize_era5_accumulations(frame):
    if frame.empty: return frame
    dkeys=[c for c in ["source","version","lat","lon","valid_time_utc"] if c in frame]
    sort=[c for c in ["source","version","lat","lon","valid_time_utc"] if c in frame]
    d=frame.drop_duplicates(dkeys,keep="last").sort_values(sort).copy()
    groups=[c for c in ["source","version","lat","lon"] if c in d]
    for col,out,scale in [("_tp_accum_m","precip_mm",1000),("_ssrd_accum_jm2","ssrd_wm2",1/3600)]:
        if col not in d: continue
        delta=d.groupby(groups,dropna=False)[col].diff()
        first=d.groupby(groups,dropna=False).cumcount().eq(0)
        reset=delta.lt(-1e-8); delta.loc[reset]=d.loc[reset,col]; delta.loc[first]=np.nan
        d[out]=delta.clip(lower=0)*scale
        for idx in d.index[reset]: d.at[idx,"qc_flags"]=list(d.at[idx,"qc_flags"] or [])+["accumulation_reset"]
    return d

def normalize_gfs(raw_path,*,run_time_utc=None,variables=None):
    try: import eccodes
    except ImportError as exc: raise ProcessingError("GFS normalization requires eccodes") from exc
    p=Path(raw_path); side=p.with_name(p.name+".meta.json"); meta=json.loads(side.read_text()) if side.exists() else {}
    init=pd.to_datetime(run_time_utc or meta.get("initialization_time_utc"),utc=True)
    lead=int(meta.get("forecast_lead_hours",0)); valid=pd.to_datetime(meta.get("valid_time_utc") or init+pd.Timedelta(hours=lead),utc=True)
    cells={}
    with p.open("rb") as fh:
        while True:
            gid=eccodes.codes_grib_new_from_file(fh)
            if gid is None: break
            try:
                short=str(eccodes.codes_get(gid,"shortName")); level=int(eccodes.codes_get(gid,"level") or 0)
                name=GFS_NAMES.get(short)
                step_range=None
                try: step_range=eccodes.codes_get(gid,"stepRange")
                except Exception: pass
                if name in ("u100_ms","v100_ms") and level!=100: name=None
                if name in ("u10_ms","v10_ms") and level!=10: name=None
                if name is None: continue
                vals=eccodes.codes_get_values(gid); lats=eccodes.codes_get_array(gid,"latitudes"); lons=eccodes.codes_get_array(gid,"longitudes")
                if name=="precip_mm":
                    duration=_step_range_hours(step_range)
                    if duration is None:
                        raise ProcessingError(f"Cannot determine GFS APCP accumulation duration from stepRange={step_range!r} in {p}")
                    vals=np.asarray(vals,dtype="float64")/duration
                for y,x,v in zip(lats,lons,vals): cells.setdefault((round(float(y),6),round(float(x),6)),{})[name]=float(v)
            finally: eccodes.codes_release(gid)
    if not cells: raise ProcessingError(f"No recognized GFS messages in {p}")
    rows=[]
    for (lat,lon),v in cells.items():
        r={"lat":lat,"lon":lon,"valid_time_utc":valid,"run_time_utc":init,"lead_hours":lead,"source":"GFS","product":"forecast","version":"gfs_oper","state_code":(meta.get("state") or {}).get("code"),"ingested_at_utc":pd.to_datetime(meta.get("ingestion_timestamp_utc"),utc=True),"qc_flags":[]}
        r.update(v); r=_derive(r)
        for c in ("precip_mm","ssrd_wm2"):
            if c in r: r[c]=max(0,float(r[c]))
        rows.append(r)
    return pd.DataFrame(rows)

def interpolate_point_weather(grid,*,latitude,longitude):
    if not -90<=latitude<=90 or not -180<=longitude<=180: raise ProcessingError("Invalid point coordinates")
    variables=[c for c in ["t2m_c","td2m_c","rh_pct","wind10m_ms","wind100m_ms","gust_ms","precip_mm","ssrd_wm2","tcc_pct","msl_hpa"] if c in grid]
    rows=[]
    groupcols=[c for c in ["source","product","run_time_utc","valid_time_utc","version"] if c in grid]
    for key,g in grid.groupby(groupcols,dropna=False):
        lats=np.sort(g.lat.unique()); lons=np.sort(g.lon.unique())
        y0=max((v for v in lats if v<=latitude),default=lats[0]); y1=min((v for v in lats if v>=latitude),default=lats[-1])
        x0=max((v for v in lons if v<=longitude),default=lons[0]); x1=min((v for v in lons if v>=longitude),default=lons[-1])
        wx=0 if x1==x0 else (longitude-x0)/(x1-x0); wy=0 if y1==y0 else (latitude-y0)/(y1-y0)
        indexed=g.set_index(["lat","lon"]); r={}
        for col in variables:
            vals=[]
            for y,x,w in [(y0,x0,(1-wy)*(1-wx)),(y0,x1,(1-wy)*wx),(y1,x0,wy*(1-wx)),(y1,x1,wy*wx)]:
                try: z=float(indexed.loc[(y,x),col]); vals.append((z,w))
                except Exception: pass
            den=sum(w for _,w in vals); r[col]=sum(v*w for v,w in vals)/den if den else np.nan
        r.update(dict(zip(groupcols,key if isinstance(key,tuple) else (key,))))
        if "u10_ms" in g and "v10_ms" in g: r["wind10m_ms"]=float(np.hypot(r.get("u10_ms",0),r.get("v10_ms",0)))
        r.update({"geo_type":"point","geo_id":f"{latitude:.5f},{longitude:.5f}","geo_name":f"{latitude:.5f},{longitude:.5f}","agg_method":"bilinear"})
        rows.append(r)
    return pd.DataFrame(rows)
