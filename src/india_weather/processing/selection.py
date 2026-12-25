"""As-of forecast and best-version reanalysis selection."""
import pandas as pd

def select_forecast_latest_as_of(forecast_rows,*,as_of_utc):
    if forecast_rows is None or forecast_rows.empty: return pd.DataFrame()
    d=forecast_rows[forecast_rows["product"].eq("forecast")].copy()
    cutoff=pd.to_datetime(as_of_utc,utc=True)
    d=d[pd.to_datetime(d.run_time_utc,utc=True)<=cutoff]
    if "ingested_at_utc" in d:
        ing=pd.to_datetime(d.ingested_at_utc,utc=True,errors="coerce")
        d=d[ing.notna() & (ing<=cutoff)]
    if d.empty: return d
    keys=[c for c in ["geo_type","geo_id","valid_time_utc"] if c in d]
    d=d.sort_values(["run_time_utc","lead_hours"],ascending=[False,True],kind="stable")
    return d.drop_duplicates(keys,keep="first").reset_index(drop=True)

def select_reanalysis_best(reanalysis_rows,*,prefer="era5_final"):
    if reanalysis_rows is None or reanalysis_rows.empty: return pd.DataFrame()
    d=reanalysis_rows[reanalysis_rows["product"].eq("reanalysis")].copy()
    if d.empty: return d
    rank={prefer:0,"era5_final":0,"era5t":1,"unknown":2}
    d["_rank"]=d.version.map(rank).fillna(3)
    keys=[c for c in ["geo_type","geo_id","valid_time_utc"] if c in d]
    sort=keys+["_rank"]
    asc=[True]*len(keys)+[True]
    if "ingested_at_utc" in d: sort+=["ingested_at_utc"]; asc += [False]
    return d.sort_values(sort,ascending=asc,kind="stable").drop_duplicates(keys).drop(columns="_rank").reset_index(drop=True)
