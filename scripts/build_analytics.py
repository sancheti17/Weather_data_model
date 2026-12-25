"""Create analytical CSVs from the completed Gold Parquet tables."""
from __future__ import annotations
import argparse, json
from pathlib import Path
import pandas as pd

def build(processed_dir="data/processed"):
    root=Path(processed_dir); gold=root/"gold"; out=root/"analytics"; out.mkdir(parents=True,exist_ok=True)
    paths={n:gold/f"{n}.parquet" for n in ("district_weather","state_weather","forecast_latest_as_of","reanalysis_best")}
    missing=[str(p) for p in paths.values() if not p.exists()]
    if missing: raise FileNotFoundError("Run the pipeline first; missing: "+", ".join(missing))
    districts=pd.read_parquet(paths["district_weather"]); states=pd.read_parquet(paths["state_weather"])
    forecast=pd.read_parquet(paths["forecast_latest_as_of"]); reanalysis=pd.read_parquet(paths["reanalysis_best"])
    summary=states.groupby(["state_code","state_name","source","product"],dropna=False).agg(
      hours=("valid_time_utc","nunique"),mean_temperature_c=("t2m_c","mean"),
      max_temperature_c=("t2m_c","max"),mean_relative_humidity_pct=("rh_pct","mean"),
      mean_wind_speed_10m_ms=("wind10m_ms","mean"),total_precipitation_mm=("precip_mm","sum"),
      mean_ghi_wm2=("ssrd_wm2","mean")).reset_index()
    summary.to_csv(out/"state_weather_summary.csv",index=False)
    dsummary=districts.groupby(["state_code","state_name","geo_id","geo_name","source","product"],dropna=False).agg(
      total_precipitation_mm=("precip_mm","sum"),mean_temperature_c=("t2m_c","mean"),
      max_temperature_c=("t2m_c","max"),hours=("valid_time_utc","nunique")).reset_index()
    dsummary.to_csv(out/"district_weather_summary.csv",index=False)
    keys=["geo_type","geo_id","valid_time_utc"]
    f=forecast.copy(); r=reanalysis.copy()
    f["valid_time_utc"]=pd.to_datetime(f.valid_time_utc,utc=True)
    r["valid_time_utc"]=pd.to_datetime(r.valid_time_utc,utc=True)
    comparison=f.merge(r[keys+["t2m_c"]].rename(columns={"t2m_c":"reanalysis_temperature_c"}),on=keys,how="inner")
    if not comparison.empty and "t2m_c" in comparison:
      comparison["temperature_error_c"]=comparison.t2m_c-comparison.reanalysis_temperature_c
      comparison["absolute_temperature_error_c"]=comparison.temperature_error_c.abs()
      accuracy=comparison.groupby(["geo_type","geo_id"],dropna=False).agg(
        matched_hours=("valid_time_utc","nunique"),mean_bias_c=("temperature_error_c","mean"),
        mean_absolute_error_c=("absolute_temperature_error_c","mean"),
        max_absolute_error_c=("absolute_temperature_error_c","max")).reset_index()
    else:
      comparison["temperature_error_c"]=pd.Series(dtype=float); comparison["absolute_temperature_error_c"]=pd.Series(dtype=float)
      accuracy=pd.DataFrame(columns=["geo_type","geo_id","matched_hours","mean_bias_c","mean_absolute_error_c","max_absolute_error_c"])
    comparison.to_csv(out/"forecast_vs_reanalysis_hourly.csv",index=False)
    accuracy.to_csv(out/"forecast_accuracy_summary.csv",index=False)
    report={"status":"success","state_summary_rows":len(summary),"district_summary_rows":len(dsummary),
      "matched_forecast_reanalysis_hours":len(comparison),"outputs":sorted(p.name for p in out.glob("*.csv")),
      "caveat":"ERA5 is a model reanalysis reference, not station truth."}
    (out/"analytics_report.json").write_text(json.dumps(report,indent=2),encoding="utf-8")
    return report

def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__); p.add_argument("--processed-dir",default="data/processed")
    a=p.parse_args(argv); print(json.dumps(build(a.processed_dir),indent=2))
if __name__=="__main__": main()
