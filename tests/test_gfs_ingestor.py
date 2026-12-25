"""Offline tests for NOAA GFS Bronze ingestion (real GRIB2 fixtures, fake HTTP)."""

from __future__ import annotations

import json
import math
from datetime import datetime, timezone
from pathlib import Path

import eccodes
import numpy as np
import pytest

from india_weather.config import load_settings
from india_weather.ingestion import gfs_ingestor as gi
from india_weather.utils.exceptions import IngestionError


# ---------------------------------------------------------------------------
# GRIB2 fixture helpers (real ecCodes-encoded GRIB2 messages, no network)
# ---------------------------------------------------------------------------

SPEC_LEVEL_TYPES = {
    "2 m above ground": ("heightAboveGround", 2),
    "10 m above ground": ("heightAboveGround", 10),
    "100 m above ground": ("heightAboveGround", 100),
    "surface": ("surface", 0),
    "entire atmosphere": ("atmosphere", 0),
    "mean sea level": ("meanSea", 0),
}


def make_grib(
    short_name: str,
    *,
    level_type: str = "surface",
    level: int = 0,
    step: int = 1,
    statistic: int | None = None,
    step_range: str | None = None,
    ni: int = 141,
    nj: int = 101,
    value: float = 280.0,
) -> bytes:
    gid = eccodes.codes_grib_new_from_samples("regular_ll_sfc_grib2")
    try:
        eccodes.codes_set(gid, "Ni", ni)
        eccodes.codes_set(gid, "Nj", nj)
        # 0.25 deg India-wide grid covering MH, GA and SK bboxes.
        eccodes.codes_set(gid, "latitudeOfFirstGridPointInDegrees", 30.0)
        eccodes.codes_set(gid, "latitudeOfLastGridPointInDegrees", 5.0)
        eccodes.codes_set(gid, "longitudeOfFirstGridPointInDegrees", 65.0)
        eccodes.codes_set(gid, "longitudeOfLastGridPointInDegrees", 100.0)
        lt, lv = SPEC_LEVEL_TYPES.get(level_type, ("surface", 0))
        eccodes.codes_set(gid, "typeOfLevel", lt)
        eccodes.codes_set(gid, "level", level)
        if statistic is not None:
            eccodes.codes_set(gid, "productDefinitionTemplateNumber", 8)
            eccodes.codes_set(gid, "typeOfStatisticalProcessing", statistic)
            eccodes.codes_set(gid, "forecastTime", 0)
            eccodes.codes_set(gid, "stepRange", step_range or f"0-{step}")
        else:
            eccodes.codes_set(gid, "step", step)
        # ecCodes resolves the 100 m wind short names as 100u/100v (canonicalised
        # back to u/v by the ingestor, matching NOAA GFS GRIB2).
        if level == 100 and short_name in ("u", "v"):
            short_name = f"100{short_name}"
        eccodes.codes_set(gid, "shortName", short_name)
        # Match NOAA GFS GRIB2 parameter IDs (units kg m**-2 / W m**-2).
        if short_name == "tp":
            eccodes.codes_set(gid, "paramId", 228228)
        elif short_name == "sdswrf":
            eccodes.codes_set(gid, "paramId", 235035)
        eccodes.codes_set_values(gid, np.full(ni * nj, value, dtype="float64"))
        return eccodes.codes_get_message(gid)
    finally:
        eccodes.codes_release(gid)


def all_messages(step: int = 1, *, include_accum: bool = True) -> bytes:
    """Build the same 12-message payload as real GFS 0.25 for one lead."""
    parts = [
        make_grib("2t", level_type="2 m above ground", step=step, value=300.0),
        make_grib("2d", level_type="2 m above ground", step=step, value=290.0),
        make_grib("2r", level_type="2 m above ground", step=step, value=60.0),
        make_grib("10u", level_type="10 m above ground", step=step, value=4.0),
        make_grib("10v", level_type="10 m above ground", step=step, value=-2.0),
        make_grib("u", level_type="100 m above ground", level=100, step=step, value=7.0),
        make_grib("v", level_type="100 m above ground", level=100, step=step, value=-3.0),
        make_grib("gust", step=step, value=9.0),
        make_grib("tcc", level_type="entire atmosphere", step=step, value=45.0),
        make_grib("prmsl", level_type="mean sea level", step=step, value=101325.0),
    ]
    if include_accum:
        parts.extend([
            make_grib("tp", step=step, statistic=1, step_range=f"0-{step}", value=0.5),
            make_grib("sdswrf", step=step, statistic=0, step_range=f"0-{step}", value=250.0),
        ])
    return b"".join(parts)


class FakeResponse:
    def __init__(self, content: bytes | str = b"", status_code: int = 200, url: str = "https://fake",
                 headers: dict[str, str] | None = None):
        if isinstance(content, str):
            self.text = content
            self.content = content.encode("utf-8")
        else:
            self.content = content
            self.text = content.decode("utf-8", errors="replace")
        self.status_code = status_code
        self.url = url
        self.headers = headers or {}


class FakeSession:
    """Fake requests session that can serve .idx + GRIB message byte ranges."""

    def __init__(self, idx_text: str = "", grib_payload: bytes = b"", *, fail_404: bool = False):
        self.idx_text = idx_text
        self.grib_payload = grib_payload
        self.fail_404 = fail_404
        self.calls: list[dict] = []
        self.responses: dict[tuple[str, str], list[FakeResponse | Exception]] = {}

    def queue(self, url: str, method: str, value: FakeResponse | Exception) -> None:
        self.responses.setdefault((url, method), []).append(value)

    def get(self, url, params=None, headers=None, timeout=None):
        entry = {"url": url, "params": params, "headers": headers, "timeout": timeout}
        self.calls.append(entry)
        hdrs = headers or {}
        rng = hdrs.get("Range")
        key = (url, rng or "GET")
        queued = self.responses.get(key)
        if queued:
            item = queued.pop(0)
            if isinstance(item, Exception):
                raise item
            return item
        if self.fail_404:
            return FakeResponse("not found", status_code=404, url=url)
        if rng:
            start, end = (int(x) for x in rng.replace("bytes=", "").split("-"))
            chunk = self.grib_payload[start:end + 1]
            return FakeResponse(
                chunk, status_code=206, url=url,
                headers={"Content-Range": f"bytes {start}-{end}/{len(self.grib_payload)}"},
            )
        if url.endswith(".idx"):
            return FakeResponse(self.idx_text, url=url)
        if url.startswith("https://nomads.ncep.noaa.gov/"):
            return FakeResponse(self.grib_payload, url=url)
        return FakeResponse("not found", status_code=404, url=url)


def fake_idx(step: int = 1) -> tuple[str, list[bytes]]:
    """Return a realistic .idx and aligned message payloads for 12 variables."""
    specs = [
        ("PRMSL", "mean sea level", "meanSea", 0, None, None, 101325.0),
        ("GUST", "surface", "surface", 0, None, None, 9.0),
        ("TMP", "2 m above ground", "heightAboveGround", 2, None, None, 300.0),
        ("DPT", "2 m above ground", "heightAboveGround", 2, None, None, 290.0),
        ("RH", "2 m above ground", "heightAboveGround", 2, None, None, 60.0),
        ("UGRD", "10 m above ground", "heightAboveGround", 10, None, None, 4.0),
        ("VGRD", "10 m above ground", "heightAboveGround", 10, None, None, -2.0),
        ("APCP", "surface", "surface", 0, 1, f"0-{step} hour acc fcst", 0.5),
        ("DSWRF", "surface", "surface", 0, 0, f"0-{step} hour ave fcst", 250.0),
        ("TCDC", "entire atmosphere", "atmosphere", 0, None, None, 45.0),
        ("TCDC", "entire atmosphere", "atmosphere", 0, 0, f"0-{step} hour ave fcst", 40.0),
        ("UGRD", "100 m above ground", "heightAboveGround", 100, None, None, 7.0),
        ("VGRD", "100 m above ground", "heightAboveGround", 100, None, None, -3.0),
    ]
    short_by_abi = {
        "TMP": "2t", "DPT": "2d", "RH": "2r", "UGRD": "10u", "VGRD": "10v",
        "GUST": "gust", "APCP": "tp", "DSWRF": "sdswrf", "TCDC": "tcc", "PRMSL": "prmsl",
    }
    lines: list[str] = []
    messages: list[bytes] = []
    offset = 0
    for num, (abi, level, lt, lv, statistic, stat, val) in enumerate(specs, start=1):
        short = short_by_abi[abi]
        if abi == "UGRD" and lv == 100:
            short = "u"
        if abi == "VGRD" and lv == 100:
            short = "v"
        msg = make_grib(
            short, level_type=lt, level=lv, step=step,
            statistic=statistic, step_range=f"0-{step}" if statistic is not None else None,
            value=val,
        )
        messages.append(msg)
        stat_text = stat or (f"{step} hour fcst" if step else "anl")
        lines.append(f"{num}:{offset}:d=2026040100:{abi}:{level}:{stat_text}:")
        offset += len(msg)
    return "\n".join(lines) + "\n", b"".join(messages)


CONFIG_PATH = Path(__file__).resolve().parents[1] / "config" / "settings.yaml"


@pytest.fixture(scope="module")
def config():
    return load_settings(CONFIG_PATH)


@pytest.fixture
def ingestor(config, tmp_path):
    cfg = dict(config.gfs)
    cfg["ingestion"] = {**cfg["ingestion"], "max_retries": 2, "backoff_seconds": 0.001,
                        "max_backoff_seconds": 0.002}
    return gi.GFSIngestor(cfg, tmp_path / "raw", sleep_fn=lambda _s: None,
                          now_fn=lambda: datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc))


@pytest.fixture
def state(config):
    return config.states[0]


# ---------------------------------------------------------------------------
# Planning & identity
# ---------------------------------------------------------------------------


def test_plan_runs_starts_three_days_before_and_ends_on_last_day(ingestor):
    runs = ingestor.plan_runs("2026-04-01T00:00:00Z", "2026-04-07T23:00:00Z")
    assert len(runs) == 10
    assert runs[0] == datetime(2026, 3, 29, 0, tzinfo=timezone.utc)
    assert runs[-1] == datetime(2026, 4, 7, 0, tzinfo=timezone.utc)
    assert all(r.hour == 0 for r in runs)


def test_plan_runs_supports_all_cycles_and_pre_run_override(ingestor):
    runs = ingestor.plan_runs("2026-04-01T00:00:00Z", "2026-04-02T23:00:00Z",
                              cycles_utc=[0, 6, 12, 18], pre_run_days=1)
    assert [r.strftime("%m%d%H") for r in runs] == [
        "033100", "033106", "033112", "033118",
        "040100", "040106", "040112", "040118",
        "040200", "040206", "040212", "040218",
    ]


def test_plan_lead_hours_hourly_to_120_then_3_hourly_to_240(ingestor):
    leads = ingestor.plan_lead_hours("2026-03-29T00:00:00Z", "2026-04-07T23:00:00Z")
    assert leads[0:121] == list(range(0, 121))
    assert leads[121:] == list(range(123, 241, 3))
    assert max(leads) >= 72


def test_plan_lead_hours_last_run_reaches_three_days_ahead(ingestor):
    leads = ingestor.plan_lead_hours("2026-04-07T00:00:00Z", "2026-04-07T23:00:00Z")
    assert leads == list(range(0, 96))
    assert max(leads) >= 72


def test_plan_lead_hours_explicit_cap_for_smoke_tests(ingestor):
    assert ingestor.plan_lead_hours("2026-04-01T00:00:00Z",
                                    "2026-04-07T23:00:00Z", max_lead_hours=6) == [0, 1, 2, 3, 4, 5, 6]


def test_dedup_key_is_source_model_init_lead_only(ingestor, state, config):
    k1 = ingestor.dedup_key("2026-04-01T00:00:00Z", 6)
    k2 = ingestor.dedup_key("2026-04-01T00:00:00Z", 6)
    assert k1 == k2
    assert ingestor.dedup_key("2026-04-01T00:00:00Z", 7) != k1
    assert ingestor.dedup_key("2026-04-01T06:00:00Z", 6) != k1
    other_model = gi.GFSIngestor({**config.gfs, "product": "gfs_0p25_alt"},
                                 ingestor.raw_dir.parent)
    assert other_model.dedup_key("2026-04-01T00:00:00Z", 6) != k1
    # Different states share the same dedup identity for the same run/lead.
    assert ingestor.bronze_path("2026-04-01T00:00:00Z", 6, state) != ingestor.bronze_path(
        "2026-04-01T00:00:00Z", 6, config.states[1])


# ---------------------------------------------------------------------------
# Request construction, idx parsing and statistics selection
# ---------------------------------------------------------------------------


def test_nomads_params_include_all_variables_and_grid_aligned_subregion(ingestor, state):
    params = ingestor._nomads_params(datetime(2026, 12, 25, 0, tzinfo=timezone.utc), 6, state)
    assert params["file"] == "gfs.t00z.pgrb2.0p25.f006"
    assert params["dir"] == "/gfs.20261225/00/atmos"
    assert params["var_TMP"] == "on" and params["var_DSWRF"] == "on"
    assert params["lev_100_m_above_ground"] == "on"
    assert params["lev_entire_atmosphere"] == "on"
    assert float(params["leftlon"]) <= state["bbox"]["west"]
    assert float(params["rightlon"]) >= state["bbox"]["east"]
    assert float(params["toplat"]) >= state["bbox"]["north"]
    assert float(params["bottomlat"]) <= state["bbox"]["south"]


def test_idx_selection_prefers_period_accum_and_instant_cloud(ingestor):
    idx_text, _ = fake_idx(120)
    # Replace with realistic f120 statistics: period 114-120 vs cumulative 0-5 day.
    lines = [
        line.replace("0-120 hour acc fcst", "114-120 hour acc fcst")
        for line in idx_text.splitlines()
    ]
    lines.append("14:999999999:d=2026040100:APCP:surface:0-5 day acc fcst:")
    entries = gi.GFSIngestor._parse_idx("\n".join(lines))
    chosen = ingestor._select_idx_entries(entries, 120)
    assert len(chosen) == len(ingestor.variables)
    apcp = next(c for c in chosen if c["abi"] == "APCP")
    assert apcp["stat"] == "114-120 hour acc fcst"
    tcc = next(c for c in chosen if c["abi"] == "TCDC")
    assert tcc["stat"] == "120 hour fcst"
    dswrf = next(c for c in chosen if c["abi"] == "DSWRF")
    assert "ave" in dswrf["stat"]


def test_f000_allows_missing_accumulation_messages(ingestor):
    idx_text, _ = fake_idx(0)
    no_accum = "\n".join(
        line for line in idx_text.splitlines()
        if ":APCP:" not in line and ":DSWRF:" not in line
    ) + "\n"
    entries = gi.GFSIngestor._parse_idx(no_accum)
    chosen = ingestor._select_idx_entries(entries, 0)
    assert len(chosen) == 10
    assert not any(c["abi"] in ("APCP", "DSWRF") for c in chosen)


# ---------------------------------------------------------------------------
# HTTP retries, backends and validation
# ---------------------------------------------------------------------------


def test_retry_on_transient_errors(ingestor):
    s = FakeSession()
    s.queue("https://fake/data", "GET", FakeResponse("busy", status_code=503))
    s.queue("https://fake/data", "GET", FakeResponse("ok", status_code=200))
    ingestor._session = s
    resp = ingestor._request_with_retries("https://fake/data")
    assert resp.text == "ok"
    assert len(s.calls) == 2


def test_no_retry_on_404_and_400(ingestor):
    s = FakeSession()
    s.queue("https://fake/missing", "GET", FakeResponse("nope", status_code=404))
    s.queue("https://fake/bad", "GET", FakeResponse("bad", status_code=400))
    ingestor._session = s
    assert ingestor._request_with_retries("https://fake/missing") is None
    assert len(s.calls) == 1
    with pytest.raises(IngestionError, match="Non-retryable HTTP 400"):
        ingestor._request_with_retries("https://fake/bad")
    assert len(s.calls) == 2


def test_nomads_old_data_raises_fallback_error(ingestor):
    s = FakeSession()
    s.queue("https://nomads.ncep.noaa.gov/cgi-bin/filter_gfs_0p25.pl", "GET",
            FakeResponse("<title>Request for Old Data</title>", status_code=403))
    ingestor._session = s
    with pytest.raises(gi.GFSOldDataError):
        ingestor._fetch_nomads(datetime(2026, 4, 1, tzinfo=timezone.utc), 1, {"bbox": {"north": 22, "south": 15, "west": 72, "east": 81}})


def test_auto_backend_selects_nomads_recent_and_aws_historical(ingestor):
    assert ingestor._choose_backend(datetime(2026, 12, 24, tzinfo=timezone.utc)) == "nomads"
    assert ingestor._choose_backend(datetime(2026, 4, 1, tzinfo=timezone.utc)) == "aws_s3"


def test_fetch_resource_falls_back_from_nomads_to_aws(ingestor, state):
    idx_text, payload = fake_idx(1)
    s = FakeSession(idx_text=idx_text, grib_payload=payload)
    s.queue(ingestor.endpoints["nomads_filter"], "GET",
            FakeResponse("<title>Request for Old Data</title>", status_code=403))
    ingestor._session = s
    data, meta = ingestor._fetch_resource(datetime(2026, 4, 1, tzinfo=timezone.utc), 1, state)
    assert meta["backend"] == "aws_s3"
    assert len(gi._split_grib_messages(data)) == 12


def test_aws_range_fetch_crops_to_state_bbox(ingestor, state):
    idx_text, payload = fake_idx(1)
    ingestor._session = FakeSession(idx_text=idx_text, grib_payload=payload)
    data, meta = ingestor._fetch_aws_s3(datetime(2026, 4, 1, tzinfo=timezone.utc), 1, state)
    assert len(meta["source_byte_ranges"]) == len(ingestor.variables)  # 12 selected of 13 idx messages
    assert meta["cropped"] is True
    messages = gi._split_grib_messages(data)
    assert len(messages) == 12
    gid = eccodes.codes_new_from_message(messages[0])
    ni, nj = eccodes.codes_get(gid, "Ni"), eccodes.codes_get(gid, "Nj")
    assert ni < 141 and nj < 101
    assert float(eccodes.codes_get(gid, "longitudeOfFirstGridPointInDegrees")) >= state["bbox"]["west"] - 3
    eccodes.codes_release(gid)


def test_nomads_duplicate_messages_are_filtered_without_repacking(ingestor):
    payload = all_messages(1) + make_grib("tp", step=1, statistic=1, step_range="0-1") + \
        make_grib("tcc", level_type="entire atmosphere", step=1, statistic=0, step_range="0-1")
    filtered = ingestor._filter_nomads_messages(payload)
    assert len(gi._split_grib_messages(filtered)) == 12
    assert filtered.count(make_grib("tp", step=1, statistic=1, step_range="0-1")) == 1


def test_incomplete_range_download_raises(ingestor, state):
    idx_text, payload = fake_idx(1)
    s = FakeSession(idx_text=idx_text, grib_payload=payload)
    # Corrupt the Content-Range response for the first selected message.
    ingestor._session = s
    orig = s.get
    def short_read(url, params=None, headers=None, timeout=None):
        r = orig(url, params=params, headers=headers, timeout=timeout)
        if headers and headers.get("Range") and len(r.content) > 10:
            r.content = r.content[:-10]
        return r
    s.get = short_read
    with pytest.raises(IngestionError, match="Incomplete GFS download"):
        ingestor._fetch_aws_s3(datetime(2026, 4, 1, tzinfo=timezone.utc), 1, state)


def test_validation_fails_when_required_variable_missing(ingestor):
    # Drop the 100 m U wind message by inspecting shortName before releasing.
    msgs = []
    for m in gi._split_grib_messages(all_messages(1)):
        g = eccodes.codes_new_from_message(m)
        short = eccodes.codes_get(g, "shortName")
        eccodes.codes_release(g)
        if short not in ("u", "100u"):
            msgs.append(m)
    payload = b"".join(msgs)
    with pytest.raises(IngestionError, match="missing required variables"):
        gi._describe_grib_messages(eccodes, payload, expected_variables=ingestor.variables, lead_hours=1)


# ---------------------------------------------------------------------------
# Bronze writing, metadata, idempotency, orchestration
# ---------------------------------------------------------------------------


def test_fetch_run_writes_metadata_and_grib2(ingestor, state):
    idx_text, payload = fake_idx(1)
    ingestor._session = FakeSession(idx_text=idx_text, grib_payload=payload)
    run_dir = ingestor.fetch_run(run_time_utc="2026-04-01T00:00:00Z", state=state, lead_hours=[1])
    assert run_dir.name == "run=2026040100"
    path = ingestor.bronze_path("2026-04-01T00:00:00Z", 1, state)
    assert path.is_file() and path.read_bytes().startswith(b"GRIB")
    assert not path.with_name(path.name + ".part").exists()
    meta = json.loads(path.with_name(path.name + ".meta.json").read_text())
    for field in ("source", "model", "initialization_time_utc", "forecast_lead_hours",
                  "valid_time_utc", "file_url", "ingestion_timestamp_utc", "dedup_key",
                  "sha256", "size_bytes", "grib_messages", "bbox", "backend"):
        assert field in meta, field
    assert meta["source"] == "GFS"
    assert meta["model"] == "gfs_0p25"
    assert meta["initialization_time_utc"] == "2026-04-01T00:00:00Z"
    assert meta["forecast_lead_hours"] == 1
    assert meta["valid_time_utc"] == "2026-04-01T01:00:00Z"
    assert meta["ingestion_timestamp_utc"] == "2026-12-25T12:00:00Z"
    assert meta["sha256"] == gi._sha256_file(path)
    assert len(meta["grib_messages"]) == 12
    assert ingestor.manifest_path.is_file()
    manifest = json.loads(ingestor.manifest_path.read_text())
    assert meta["bronze_relative_path"] in manifest["entries"]


def test_fetch_run_is_idempotent_and_archives_corrupt_files(ingestor, state):
    idx_text, payload = fake_idx(1)
    s = FakeSession(idx_text=idx_text, grib_payload=payload)
    ingestor._session = s
    ingestor.fetch_run(run_time_utc="2026-04-01T00:00:00Z", state=state, lead_hours=[1])
    calls_after_first = len(s.calls)
    ingestor.fetch_run(run_time_utc="2026-04-01T00:00:00Z", state=state, lead_hours=[1])
    assert len(s.calls) == calls_after_first  # duplicate skipped without HTTP

    path = ingestor.bronze_path("2026-04-01T00:00:00Z", 1, state)
    path.write_bytes(b"GRIB-corrupted")
    ingestor.fetch_run(run_time_utc="2026-04-01T00:00:00Z", state=state, lead_hours=[1])
    assert path.read_bytes().startswith(b"GRIB")
    assert any(".incomplete-" in p.name for p in path.parent.iterdir())


def test_ingest_all_keeps_older_runs_when_new_run_arrives(ingestor, config):
    idx_text, payload = fake_idx(1)
    ingestor._session = FakeSession(idx_text=idx_text, grib_payload=payload)
    states = config.states
    first = ingestor.ingest_all(states=states, runs=["2026-04-01T00:00:00Z"], max_lead_hours=1)
    assert first["downloaded"] == 6 and first["skipped"] == 0  # f000 + f001 x 3 states
    old_files = {
        s["code"]: ingestor.bronze_path("2026-04-01T00:00:00Z", 1, s).read_bytes()
        for s in states
    }
    second = ingestor.ingest_all(states=states, runs=["2026-04-02T00:00:00Z"], max_lead_hours=1)
    assert second["downloaded"] == 6
    for s in states:
        assert ingestor.bronze_path("2026-04-01T00:00:00Z", 1, s).read_bytes() == old_files[s["code"]]
        assert ingestor.bronze_path("2026-04-02T00:00:00Z", 1, s).is_file()
    manifest = json.loads(ingestor.manifest_path.read_text())
    assert len(manifest["entries"]) == 12


def test_ingest_all_records_unavailable_and_strict_mode(ingestor, state):
    ingestor._session = FakeSession(fail_404=True)
    summary = ingestor.ingest_all(states=[state], runs=["2026-04-01T00:00:00Z"], max_lead_hours=1)
    assert summary["downloaded"] == 0
    assert len(summary["unavailable"]) == 2  # f000 and f001
    with pytest.raises(IngestionError, match="unavailable"):
        ingestor.ingest_all(states=[state], runs=["2026-04-01T00:00:00Z"],
                            max_lead_hours=1, strict=True)


def test_cli_dry_run(config, capsys):
    from india_weather.ingestion.gfs_ingestor import main
    rc = main(["--config", str(CONFIG_PATH), "--runs", "2", "--dry-run"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "run=2026032900" in out
    assert "leads=161" in out


def test_period_hours_helper():
    assert gi.GFSIngestor._period_hours("0-1 hour acc fcst") == (0, 1)
    assert gi.GFSIngestor._period_hours("114-120 hour acc fcst") == (114, 6)
    assert gi.GFSIngestor._period_hours("0-5 day acc fcst") == (0, 120)
