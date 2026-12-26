from pathlib import Path
import pandas as pd
from india_weather.processing.selection import select_forecast_latest_as_of, select_reanalysis_best
from scripts.run_scenarios import build

def test_final_reanalysis_is_preferred_without_deleting_era5t():
    frame=pd.DataFrame([
      {"geo_type":"state","geo_id":"MH","valid_time_utc":"2026-04-01T00:00Z","product":"reanalysis","version":"era5t","t2m_c":29.0},
      {"geo_type":"state","geo_id":"MH","valid_time_utc":"2026-04-01T00:00Z","product":"reanalysis","version":"era5_final","t2m_c":28.5}])
    best=select_reanalysis_best(frame)
    assert best.iloc[0].version=="era5_final" and len(frame)==2

def test_late_arrival_is_excluded_from_earlier_asof_view():
    frame=pd.DataFrame([
      {"geo_type":"state","geo_id":"MH","valid_time_utc":"2026-04-03T00:00Z","product":"forecast","run_time_utc":"2026-04-02T00:00Z","lead_hours":24,"ingested_at_utc":"2026-04-02T01:00Z"},
      {"geo_type":"state","geo_id":"MH","valid_time_utc":"2026-04-03T00:00Z","product":"forecast","run_time_utc":"2026-04-01T00:00Z","lead_hours":48,"ingested_at_utc":"2026-04-03T02:00Z"}])
    early=select_forecast_latest_as_of(frame,as_of_utc="2026-04-02T12:00Z")
    late=select_forecast_latest_as_of(frame,as_of_utc="2026-04-03T12:00Z")
    # Canonical selection normalizes run_time_utc to tz-aware Timestamps;
    # compare instants rather than string formatting.
    assert pd.Timestamp(early.iloc[0].run_time_utc)==pd.Timestamp("2026-04-02T00:00Z")
    assert pd.Timestamp(late.iloc[0].run_time_utc)==pd.Timestamp("2026-04-02T00:00Z")

def test_scenario_runner_generates_report(tmp_path):
    report=build(str(tmp_path))
    assert report["synthetic_fixture_only"] is True
    assert report["best_reanalysis_version"]=="era5_final"
    assert (Path(tmp_path)/"scenario_report.json").exists()
