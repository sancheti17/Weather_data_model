"""As-of safe selection views for overlapping forecasts and ERA5 revisions."""
from __future__ import annotations
import pandas as pd
from india_weather.utils.exceptions import ProcessingError

def select_forecast_latest_as_of(forecast_rows, *, as_of_utc: str):
    if forecast_rows is None or forecast_rows.empty: return pd.DataFrame()
    df=forecast_rows[forecast_rows["product"].eq("forecast")].copy()
    asof=pd.to_datetime(as_of_utc,utc=True)
    df=df[pd.to_datetime(df["run_time_utc"],utc=True)<=asof]
    if "ingested_at_utc" in df:
        ing=pd.to_datetime(df["ingested_at_utc"],utc=True,errors="coerce")
        df=df[ing.isna() | (ing<=asof)]
    if df.empty: return df
    keys=[c for c in ["geo_type","geo_id","valid_time_utc"] if c in df]
    df=df.sort_values(["run_time_utc","lead_hours"],ascending=[False,True],kind="stable")
    return df.drop_duplicates(keys,keep="first").reset_index(drop=True)

def select_reanalysis_best(reanalysis_rows, *, prefer: str="era5_final"):
    if reanalysis_rows is None or reanalysis_rows.empty: return pd.DataFrame()
    df=reanalysis_rows[reanalysis_rows["product"].eq("reanalysis")].copy()
    if df.empty: return df
    priority={prefer:0,"era5_final":0,"era5t":1,"unknown":2}
    df["_priority"]=df["version"].map(priority).fillna(3)
    keys=[c for c in ["geo_type","geo_id","valid_time_utc"] if c in df]
    sort_cols=keys+["_priority"]
    if "ingested_at_utc" in df: sort_cols += ["ingested_at_utc"]
    df=df.sort_values(sort_cols,ascending=[True]*len(keys)+[True]+([False] if "ingested_at_utc" in df else []),kind="stable")
    return df.drop_duplicates(keys,keep="first").drop(columns="_priority").reset_index(drop=True)
