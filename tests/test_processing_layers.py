from __future__ import annotations
import pandas as pd
import pytest

from india_weather.processing.normalize import finalize_era5_accumulations, interpolate_point_weather, normalize_era5, normalize_gfs, _step_range_hours
from india_weather.processing.aggregate import aggregate_to_districts
from india_weather.processing.selection import select_forecast_latest_as_of, select_reanalysis_best


def test_accumulation_differencing_and_reset():
    frame=pd.DataFrame({
        "lat":[20.0]*4,"lon":[75.0]*4,
        "valid_time_utc":pd.date_range("2026-04-01",periods=4,freq="h",tz="UTC"),
        "_tp_accum_m":[0.001,0.003,0.0005,0.002],
        "_ssrd_accum_jm2":[3600,10800,1800,5400],
        "qc_flags":[[],[],[],[]],
    })
    result=finalize_era5_accumulations(frame)
    assert result.precip_mm.iloc[1]==pytest.approx(2.0)
    assert result.precip_mm.iloc[2]==pytest.approx(0.5)
    assert "accumulation_reset" in result.qc_flags.iloc[2]
    assert result.ssrd_wm2.iloc[1]==pytest.approx(2.0)


def test_area_weighted_aggregate_and_vector_wind():
    grid=pd.DataFrame({
        "lat":[20.0,20.0],"lon":[75.0,75.25],"cell_index":[0,1],
        "source":["GFS"]*2,"product":["forecast"]*2,"run_time_utc":[pd.Timestamp("2026-04-01T00:00Z")]*2,
        "valid_time_utc":[pd.Timestamp("2026-04-01T01:00Z")]*2,"version":["gfs_oper"]*2,
        "lead_hours":[1,1],"t2m_c":[20.0,24.0],"u10_ms":[3.0,0.0],"v10_ms":[0.0,4.0],
    })
    weights={"grid_lats":[20.0],"grid_lons":[75.0,75.25],"geometries":{"D1":{
        "geo_id":"D1","geo_name":"District","state_code":"MH","state_name":"Maharashtra",
        "weights":[{"cell_index":0,"weight":0.25},{"cell_index":1,"weight":0.75}],
        "source_cell_count":2,"agg_method":"area_weighted","coverage_fraction":1.0}}}
    result=aggregate_to_districts(grid=grid,weights=weights)
    assert result.iloc[0].t2m_c==pytest.approx(23.0)
    assert result.iloc[0].wind10m_ms==pytest.approx((0.75**2 + 3.0**2)**0.5)


def test_forecast_selection_respects_as_of_and_late_run():
    frame=pd.DataFrame([
        {"geo_type":"state","geo_id":"MH","valid_time_utc":"2026-04-03T00:00Z","product":"forecast","run_time_utc":"2026-04-01T00:00Z","lead_hours":48},
        {"geo_type":"state","geo_id":"MH","valid_time_utc":"2026-04-03T00:00Z","product":"forecast","run_time_utc":"2026-04-02T00:00Z","lead_hours":24},
        {"geo_type":"state","geo_id":"MH","valid_time_utc":"2026-04-03T00:00Z","product":"forecast","run_time_utc":"2026-04-02T06:00Z","lead_hours":18},
    ])
    selected=select_forecast_latest_as_of(frame,as_of_utc="2026-04-02T03:00:00Z")
    assert len(selected)==1
    assert pd.Timestamp(selected.iloc[0].run_time_utc)==pd.Timestamp("2026-04-02T00:00Z")


def test_reanalysis_final_beats_preliminary():
    frame=pd.DataFrame([
        {"geo_type":"district","geo_id":"D1","valid_time_utc":"2026-04-01T00:00Z","product":"reanalysis","version":"era5t","t2m_c":20},
        {"geo_type":"district","geo_id":"D1","valid_time_utc":"2026-04-01T00:00Z","product":"reanalysis","version":"era5_final","t2m_c":21},
    ])
    result=select_reanalysis_best(frame)
    assert result.iloc[0].version=="era5_final"
    assert result.iloc[0].t2m_c==21


def test_bilinear_point_interpolation():
    grid=pd.DataFrame([
        {"lat":y,"lon":x,"source":"GFS","product":"forecast","run_time_utc":pd.Timestamp("2026-04-01T00:00Z"),
         "valid_time_utc":pd.Timestamp("2026-04-01T01:00Z"),"version":"gfs_oper","t2m_c":10+y+x}
        for y in [10.0,11.0] for x in [70.0,71.0]
    ])
    result=interpolate_point_weather(grid,latitude=10.5,longitude=70.5)
    assert result.iloc[0].t2m_c==pytest.approx(91.0)


def test_gfs_period_accumulation_duration_parser():
    assert _step_range_hours("114-120") == 6
    assert _step_range_hours("0-3") == 3
    assert _step_range_hours("120-120") is None
    assert _step_range_hours("unknown") is None


def test_era5_native_short_names_normalize_to_canonical_fields(tmp_path):
    import numpy as np
    import xarray as xr
    times=pd.date_range("2026-04-01",periods=2,freq="h")
    ds=xr.Dataset(
        {
            "t2m":(("valid_time","latitude","longitude"),np.full((2,1,1),293.15)),
            "d2m":(("valid_time","latitude","longitude"),np.full((2,1,1),283.15)),
            "tp":(("valid_time","latitude","longitude"),np.array([[[0.001]],[[0.003]]])),
            "ssrd":(("valid_time","latitude","longitude"),np.array([[[3600.]],[[7200.]]])),
            "u10":(("valid_time","latitude","longitude"),np.full((2,1,1),3.0)),
            "v10":(("valid_time","latitude","longitude"),np.full((2,1,1),4.0)),
            "tcc":(("valid_time","latitude","longitude"),np.full((2,1,1),0.5)),
            "msl":(("valid_time","latitude","longitude"),np.full((2,1,1),101325.0)),
        },
        coords={"valid_time":times,"latitude":[20.0],"longitude":[75.0]},
    )
    path=tmp_path/"era5.nc"
    ds.to_netcdf(path)
    frame=normalize_era5(path)
    assert frame.t2m_c.iloc[0]==pytest.approx(20.0)
    assert frame.rh_pct.iloc[0]>0
    assert frame["_tp_accum_m"].iloc[1]==pytest.approx(0.003)
    assert frame.wind10m_ms.iloc[0]==pytest.approx(5.0)
    assert frame.tcc_pct.iloc[0]==pytest.approx(50.0)
    assert frame.msl_hpa.iloc[0]==pytest.approx(1013.25)


def test_gfs_apcp_period_accumulation_becomes_hourly_rate(tmp_path, monkeypatch):
    import json
    import sys
    from types import SimpleNamespace
    calls={"read":0}
    def next_message(_stream):
        calls["read"]+=1
        return "gid" if calls["read"]==1 else None
    fake=SimpleNamespace(
        codes_grib_new_from_file=next_message,
        codes_get=lambda gid,key: {"shortName":"tp","level":0,"stepRange":"120-123"}[key],
        codes_get_values=lambda gid:[6.0,3.0],
        codes_get_array=lambda gid,key: [20.0,20.25] if key=="latitudes" else [75.0,75.0],
        codes_release=lambda gid:None,
    )
    monkeypatch.setitem(sys.modules,"eccodes",fake)
    path=tmp_path/"gfs.grib2"
    path.write_bytes(b"fake-grib")
    sidecar=path.with_name(path.name+".meta.json")
    sidecar.write_text(json.dumps({
        "initialization_time_utc":"2026-04-01T00:00:00Z",
        "forecast_lead_hours":123,
        "valid_time_utc":"2026-04-06T03:00:00Z",
        "ingestion_timestamp_utc":"2026-04-01T01:00:00Z",
        "state":{"code":"MH"},
    }))
    result=normalize_gfs(path)
    assert result.precip_mm.tolist()==pytest.approx([2.0,1.0])
