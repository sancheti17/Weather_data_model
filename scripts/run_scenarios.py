"""Reproduce revision and late-arrival semantics with labelled synthetic fixtures."""
from __future__ import annotations
import argparse, json
from pathlib import Path
import pandas as pd
from india_weather.processing.selection import select_forecast_latest_as_of, select_reanalysis_best

def build(output_dir="examples/scenarios"):
    out=Path(output_dir); out.mkdir(parents=True,exist_ok=True)
    rev=pd.DataFrame([
      {"geo_type":"state","geo_id":"MH","valid_time_utc":"2026-04-01T00:00Z","product":"reanalysis","version":"era5t","t2m_c":29.0,"ingested_at_utc":"2026-04-06T00:00Z"},
      {"geo_type":"state","geo_id":"MH","valid_time_utc":"2026-04-01T00:00Z","product":"reanalysis","version":"era5_final","t2m_c":28.5,"ingested_at_utc":"2026-07-01T00:00Z"}])
    rev["valid_time_utc"]=pd.to_datetime(rev.valid_time_utc,utc=True); rev["ingested_at_utc"]=pd.to_datetime(rev.ingested_at_utc,utc=True)
    best=select_reanalysis_best(rev); rev.to_csv(out/"reanalysis_revision_history.csv",index=False); best.to_csv(out/"reanalysis_best_available.csv",index=False)
    fc=pd.DataFrame([
      {"geo_type":"state","geo_id":"MH","valid_time_utc":"2026-04-03T00:00Z","product":"forecast","run_time_utc":"2026-04-02T00:00Z","lead_hours":24,"ingested_at_utc":"2026-04-02T01:00Z","t2m_c":31.0},
      {"geo_type":"state","geo_id":"MH","valid_time_utc":"2026-04-03T00:00Z","product":"forecast","run_time_utc":"2026-04-01T00:00Z","lead_hours":48,"ingested_at_utc":"2026-04-03T02:00Z","t2m_c":30.0}])
    for c in ("valid_time_utc","run_time_utc","ingested_at_utc"): fc[c]=pd.to_datetime(fc[c],utc=True)
    fc.to_csv(out/"forecast_run_history.csv",index=False)
    early=select_forecast_latest_as_of(fc,as_of_utc="2026-04-02T12:00Z")
    late=select_forecast_latest_as_of(fc,as_of_utc="2026-04-03T12:00Z")
    early.assign(as_of_utc="2026-04-02T12:00Z").to_csv(out/"forecast_as_of_early.csv",index=False)
    late.assign(as_of_utc="2026-04-03T12:00Z").to_csv(out/"forecast_as_of_late.csv",index=False)
    report={"status":"success","synthetic_fixture_only":True,"reanalysis_versions_retained":len(rev),
      "best_reanalysis_version":str(best.iloc[0].version),"early_selected_run":str(early.iloc[0].run_time_utc),
      "late_selected_run":str(late.iloc[0].run_time_utc),"outputs":sorted(p.name for p in out.glob("*.csv"))}
    (out/"scenario_report.json").write_text(json.dumps(report,indent=2),encoding="utf-8"); return report

def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__); p.add_argument("--output-dir",default="examples/scenarios")
    a=p.parse_args(argv); print(json.dumps(build(a.output_dir),indent=2))
if __name__=="__main__": main()
