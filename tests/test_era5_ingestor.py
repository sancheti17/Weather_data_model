"""Offline tests for ERA5 Bronze ingestion (fake CDS client, real NetCDF files)."""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
SCRIPTS_DIR = REPO_ROOT / "scripts"
for path in (SRC_DIR, SCRIPTS_DIR):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from india_weather.config import load_settings  # noqa: E402
from india_weather.ingestion.era5_ingestor import (  # noqa: E402
    ERA5_DATASET,
    REQUIRED_ERA5_VARIABLES,
    ERA5Ingestor,
)
from india_weather.utils.exceptions import IngestionError  # noqa: E402

SETTINGS_PATH = REPO_ROOT / "config" / "settings.yaml"
START = "2026-04-01T00:00:00Z"
END = "2026-04-07T23:00:00Z"
NOW = datetime(2026, 12, 25, tzinfo=timezone.utc)


def write_netcdf(path: Path, variables: list[str] | tuple[str, ...] = REQUIRED_ERA5_VARIABLES, attrs: dict[str, str] | None = None) -> None:
    import numpy as np
    import xarray as xr

    coords = {
        "time": np.array(["2026-04-01T00:00:00", "2026-04-01T01:00:00"], dtype="datetime64[ns]"),
        "latitude": [20.0, 19.75],
        "longitude": [73.0, 73.25],
    }
    shape = (2, 2, 2)
    ds = xr.Dataset(
        {name: (("time", "latitude", "longitude"), np.ones(shape, dtype="float32")) for name in variables},
        coords=coords,
        attrs=attrs or {"title": "ERA5 final reanalysis"},
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    ds.to_netcdf(path, engine="netcdf4")
    ds.close()


class FakeCDSClient:
    """Minimal stand-in for cdsapi.Client with optional failure injection."""

    def __init__(self, *, fail_times: int = 0, error: Exception | None = None, variables=None, attrs=None, omit: tuple[str, ...] = ()) -> None:
        self.calls: list[tuple[str, dict[str, Any], str]] = []
        self.fail_times = fail_times
        self.error = error or RuntimeError("503 Service Unavailable")
        self.variables = list(variables) if variables is not None else None
        self.omit = set(omit)
        self.attrs = attrs

    def retrieve(self, name: str, request: dict[str, Any], target: str) -> dict[str, Any]:
        self.calls.append((name, request, target))
        if self.fail_times > 0:
            self.fail_times -= 1
            raise self.error
        returned_variables = self.variables or list(request["variables"])
        write_netcdf(Path(target), [v for v in returned_variables if v not in self.omit], self.attrs)
        return {"request_id": "fake-cds-request-id"}


@pytest.fixture
def era5_config() -> dict[str, Any]:
    return yaml.safe_load(SETTINGS_PATH.read_text(encoding="utf-8"))["sources"]["era5"]


@pytest.fixture
def read_settings():
    settings = load_settings(SETTINGS_PATH)
    return settings


@pytest.fixture
def inh(era5_config: dict[str, Any], tmp_path: Path) -> dict[str, Any]:
    ing = era5_config["ingestion"]
    ing = {**ing, "backoff_seconds": 0.0, "chunk_by_day": False}
    cfg = {**era5_config, "ingestion": ing}
    return cfg


def make_ingestor(cfg, tmp_path, client=None, settings=None):
    return ERA5Ingestor(
        cfg,
        tmp_path / "raw",
        client=client,
        settings=settings,
        sleep_fn=lambda _: None,
        now_fn=lambda: NOW,
    )


# ---------------------------------------------------------------------------
# Request construction & validation
# ---------------------------------------------------------------------------


def test_build_request_uses_official_cds_names(inh, read_settings):
    ingestor = make_ingestor(inh, Path("unused"))
    state = read_settings.states[0]
    req = ingestor.build_request(state, START, END)

    assert ingestor.source_config["dataset"] == ERA5_DATASET == "reanalysis-era5-single-levels"
    assert req["product_type"] == "reanalysis"
    assert req["data_format"] == "netcdf"
    assert req["download_format"] == "unarchived"
    assert "format" not in req  # current CDS key only
    assert req["area"] == [22.10, 72.60, 15.60, 80.90]  # N, W, S, E
    assert set(REQUIRED_ERA5_VARIABLES).issubset(req["variables"])
    assert req["year"] == ["2026"]
    assert req["month"] == ["04"]
    assert len(req["day"]) == 7
    assert len(req["time"]) == 168
    assert req["time"][0] == "00:00"
    day_req = ingestor.build_request(state, START, "2026-04-01T23:00:00Z")
    assert len(day_req["time"]) == 24 and day_req["day"] == ["01"]


def test_build_request_full_week_168_hours(inh, read_settings):
    ingestor = make_ingestor(inh, Path("unused"), settings=read_settings)
    req = ingestor.build_request(read_settings.states[1], START, END)
    assert len(req["time"]) == 168
    assert req["grid"] == [0.25, 0.25]


def test_build_request_legacy_format(inh, read_settings):
    ingestor = make_ingestor(inh, Path("unused"))
    req = ingestor.build_request(read_settings.states[0], START, END, legacy_format=True)
    assert req["format"] == "netcdf"
    assert "data_format" not in req
    assert "download_format" not in req


def test_missing_required_variable_never_fabricated(inh, read_settings):
    cfg = {**inh, "variables": ["2m_temperature", "total_precipitation"]}
    ingestor = make_ingestor(cfg, Path("unused"))
    with pytest.raises(IngestionError, match="missing required variables"):
        ingestor.build_request(read_settings.states[0], START, END)


@pytest.mark.parametrize(
    ("start", "end", "message"),
    [
        (END, START, "after"),
        ("2026-04-01T00:30:00Z", END, "top of an hour"),
        ("2026-04-01T00:00:00Z", "2026-04-10T23:00:00Z", "maximum"),
        ("2026-04-01T00:00:00", END, "UTC"),
    ],
)
def test_invalid_window(inh, read_settings, start, end, message):
    ingestor = make_ingestor(inh, Path("unused"))
    with pytest.raises(IngestionError, match=message):
        ingestor.build_request(read_settings.states[0], start, end)


def test_invalid_bbox(inh, read_settings):
    ingestor = make_ingestor(inh, Path("unused"))
    bad_state = {**read_settings.states[0], "bbox": {"north": 10.0, "south": 20.0, "west": 70.0, "east": 80.0}}
    with pytest.raises(IngestionError, match="Invalid bbox"):
        ingestor.build_request(bad_state, START, "2026-04-01T23:00:00Z")


# ---------------------------------------------------------------------------
# Bronze persistence, metadata & idempotency
# ---------------------------------------------------------------------------


def test_fetch_writes_bronze_file_and_sidecar(inh, read_settings, tmp_path):
    client = FakeCDSClient(attrs={"title": "ERA5 final reanalysis"})
    ingestor = make_ingestor(inh, tmp_path, client=client)
    state = read_settings.states[0]

    path = ingestor.fetch(state=state, start_utc=START, end_utc=END)
    sidecar = path.with_suffix(".meta.json")

    assert path.is_file() and sidecar.is_file()
    assert "single_levels" in path.parts and "era5" in path.parts
    assert client.calls[0][0] == ERA5_DATASET
    meta = json.loads(sidecar.read_text(encoding="utf-8"))
    assert meta["source"] == "copernicus_cds"
    assert meta["state"]["code"] == "MH"
    assert meta["window"]["hours"] == 168
    assert meta["file"]["sha256"] == ingestor.validate_file(path)["sha256"]
    assert meta["file"]["size_bytes"] == path.stat().st_size
    assert meta["acquisition_time_utc"].endswith("Z")
    assert meta["cds_request_id"] == "fake-cds-request-id"
    assert meta["version"] == "era5_final"
    assert meta["version_source"] == "netcdf_global_attributes"
    assert "CDS_API_KEY" not in sidecar.read_text(encoding="utf-8")
    assert ingestor.validate_file(path)["valid"] is True


def test_fetch_is_idempotent(inh, read_settings, tmp_path):
    client = FakeCDSClient()
    ingestor = make_ingestor(inh, tmp_path, client=client)
    state = read_settings.states[0]
    first = ingestor.fetch(state=state, start_utc=START, end_utc=END)
    second = ingestor.fetch(state=state, start_utc=START, end_utc=END)
    assert first == second
    assert len(client.calls) == 1
    assert len(list(ingestor.bronze_dir.rglob("request=*.nc"))) == 1


def test_corrupt_bronze_file_is_archived_and_refetched(inh, read_settings, tmp_path):
    client = FakeCDSClient()
    ingestor = make_ingestor(inh, tmp_path, client=client)
    state = read_settings.states[0]
    path = ingestor.fetch(state=state, start_utc=START, end_utc=END)
    path.write_bytes(b"truncated")  # simulate incomplete download

    refetched = ingestor.fetch(state=state, start_utc=START, end_utc=END)
    assert refetched == path
    assert len(client.calls) == 2
    assert list(path.parent.glob("*.incomplete-*"))


def test_missing_netcdf_variable_fails_loudly(inh, read_settings, tmp_path):
    client = FakeCDSClient(omit=("total_cloud_cover",))
    ingestor = make_ingestor(inh, tmp_path, client=client)
    with pytest.raises(IngestionError, match="Missing required ERA5 variables"):
        ingestor.fetch(state=read_settings.states[0], start_utc=START, end_utc=END)
    assert list(ingestor.bronze_dir.rglob("*.incomplete-*"))
    assert not list(ingestor.bronze_dir.rglob("request=*.nc"))


# ---------------------------------------------------------------------------
# Retries and API errors
# ---------------------------------------------------------------------------


def test_transient_503_is_retried(inh, read_settings, tmp_path):
    error = RuntimeError("HTTP 503 Service Unavailable")
    client = FakeCDSClient(fail_times=2, error=error)
    ingestor = make_ingestor(inh, tmp_path, client=client)
    path = ingestor.fetch(state=read_settings.states[0], start_utc=START, end_utc=END)
    assert path.is_file()
    assert len(client.calls) == 3


def test_auth_error_is_not_retried(inh, read_settings, tmp_path):
    client = FakeCDSClient(fail_times=99, error=RuntimeError("HTTP 401 Unauthorized"))
    ingestor = make_ingestor(inh, tmp_path, client=client)
    with pytest.raises(IngestionError, match="401"):
        ingestor.fetch(state=read_settings.states[0], start_utc=START, end_utc=END)
    assert len(client.calls) == 1


# ---------------------------------------------------------------------------
# Multi-state orchestration and revision versioning
# ---------------------------------------------------------------------------


def test_ingest_all_three_states_seven_days(inh, read_settings, tmp_path):
    cfg = {**inh, "ingestion": {**inh["ingestion"], "chunk_by_day": True}}
    client = FakeCDSClient()
    ingestor = make_ingestor(cfg, tmp_path, client=client, settings=read_settings)

    summary = ingestor.ingest_all()
    assert len(summary["files"]) == 21  # 3 states x 7 days
    assert summary["downloaded"] == 21
    assert summary["manifest"].is_file()
    manifest = json.loads(summary["manifest"].read_text(encoding="utf-8"))
    assert sorted(manifest["states"]) == ["GA", "MH", "SK"]

    second = ingestor.ingest_all()
    assert second["downloaded"] == 0
    assert second["skipped"] == 21
    assert len(client.calls) == 21


def test_expected_version_revision_tagging(inh, tmp_path):
    ingestor = make_ingestor(inh, tmp_path)
    assert ingestor.expected_version("2026-04-01T00:00:00Z", "2026-04-07T23:00:00Z")[0] == "era5_final"
    assert ingestor.expected_version("2026-12-20T00:00:00Z", "2026-12-21T23:00:00Z")[0] == "era5t"


def test_era5t_preserved_when_final_revision_arrives(inh, read_settings, tmp_path, capsys):
    """Preliminary ERA5T data stays immutable when final ERA5 is ingested later."""
    import validate_era5

    early_now = datetime(2026, 4, 8, tzinfo=timezone.utc)
    daily_cfg = {**inh, "ingestion": {**inh["ingestion"], "chunk_by_day": True}}
    ing_t = ERA5Ingestor(
        daily_cfg, tmp_path / "raw",
        client=FakeCDSClient(attrs={"title": "ERA5T preliminary data"}),
        settings=read_settings,
        now_fn=lambda: early_now,
    )
    preliminary_summary = ing_t.ingest_all()
    assert len(preliminary_summary["files"]) == 21
    assert all("version=era5t" in p.parts for p in preliminary_summary["files"])
    before = {p.name: p.read_bytes() for p in preliminary_summary["files"]}

    args = ["--raw-dir", str(tmp_path / "raw"), "--strict", "--json"]
    assert validate_era5.main(args) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["valid"] == 21 and report["missing"] == 0
    assert all(r["version"] == "era5t" for r in report["files"])

    ing_final = make_ingestor(
        daily_cfg,
        tmp_path,
        client=FakeCDSClient(attrs={"title": "ERA5 final reanalysis"}),
        settings=read_settings,
    )
    final_summary = ing_final.ingest_all()
    assert final_summary["downloaded"] == 21
    assert all("version=era5_final" in p.parts for p in final_summary["files"])
    assert all(p.read_bytes() == before[p.name] for p in preliminary_summary["files"])
    assert len(list(ing_final.bronze_dir.rglob("request=*.nc"))) == 42

    assert validate_era5.main(args) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["valid"] == 21
    assert all(r["version"] == "era5_final" and r["other_valid_versions"] == ["era5t"] for r in report["files"])
