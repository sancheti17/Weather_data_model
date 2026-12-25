"""Tests for configuration loading, validation, and environment overrides."""

from __future__ import annotations

import copy
import os
import sys
from datetime import date, datetime, timezone
from pathlib import Path

import pytest
import yaml

# Make the package importable when running plain `pytest` from the repo root.
SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from india_weather.config import (  # noqa: E402
    ConfigError,
    ConfigFileNotFoundError,
    ConfigValidationError,
    load_env_file,
    load_settings,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = REPO_ROOT / "config" / "settings.yaml"
ENV_KEYS = ("WEATHER_", "CDS_API_KEY", "CDS_API_URL", "CDSAPI_URL", "CDSAPI_KEY")


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    """Clear weather/env credentials so tests never inherit host state."""
    for key in list(os.environ):
        if key.startswith("WEATHER_") or key in ENV_KEYS:
            monkeypatch.delenv(key, raising=False)
    monkeypatch.chdir(REPO_ROOT)
    return monkeypatch


@pytest.fixture
def raw_settings() -> dict:
    return yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8"))


def write_config(tmp_path: Path, data: dict) -> Path:
    path = tmp_path / "settings.yaml"
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# Valid configuration
# ---------------------------------------------------------------------------


def test_load_default_settings() -> None:
    settings = load_settings()

    assert settings.path == CONFIG_PATH.resolve()
    assert settings.project_root == REPO_ROOT
    assert [s["name"] for s in settings.states] == ["Maharashtra", "Goa", "Sikkim"]
    assert settings.state_codes == ["MH", "GA", "SK"]

    assert settings.start_date == date(2026, 4, 1)
    assert settings.end_date == date(2026, 4, 7)
    assert settings.start_utc == datetime(2026, 4, 1, 0, 0, tzinfo=timezone.utc)
    assert settings.end_utc == datetime(2026, 4, 7, 23, 0, tzinfo=timezone.utc)
    assert settings.expected_hours == 168

    assert settings.era5["dataset"] == "reanalysis-era5-single-levels"
    assert settings.gfs["product"] == "gfs_0p25"
    assert settings.gfs["cycles_utc"] == [0, 6, 12, 18]
    assert settings.weather_variables["temperature_2m"]["target_unit"] == "celsius"
    assert settings.weather_variables["ghi"]["target_unit"] == "W/m^2"

    assert isinstance(settings.raw_dir, Path) and settings.raw_dir.is_absolute()
    assert isinstance(settings.processed_dir, Path) and settings.processed_dir.is_absolute()
    assert isinstance(settings.external_dir, Path) and settings.external_dir.is_absolute()
    assert settings.raw_dir.name == "raw"
    assert settings.log_file.name == "india_weather.log"
    assert settings.logging["level"] == "INFO"
    assert settings.credentials == {}
    assert "CDS_API_KEY" not in repr(settings)
    assert "CDS_API_KEY" not in settings.as_dict()


def test_load_explicit_config_path() -> None:
    settings = load_settings(Path("config/settings.yaml"))
    assert settings.states[0]["name"] == "Maharashtra"
    assert settings.section("sources")["era5"]["enabled"] is True


# ---------------------------------------------------------------------------
# Missing / malformed configuration
# ---------------------------------------------------------------------------


def test_missing_configuration_file(tmp_path: Path) -> None:
    with pytest.raises(ConfigFileNotFoundError, match="Config file not found") as exc:
        load_settings(tmp_path / "does_not_exist.yaml")
    assert isinstance(exc.value, ConfigError)


def test_invalid_yaml(tmp_path: Path) -> None:
    bad = tmp_path / "settings.yaml"
    bad.write_text("scope: [unclosed\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="Invalid YAML"):
        load_settings(bad)


# ---------------------------------------------------------------------------
# Invalid date range
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("mutation", "expected_message"),
    [
        (
            lambda d: d["scope"]["time_window"].update(
                start_date="2026-04-08", end_date="2026-04-07",
                start_utc="2026-04-08T00:00:00Z", end_utc="2026-04-07T23:00:00Z",
            ),
            "start_date .* is after end_date",
        ),
        (
            lambda d: d["scope"]["time_window"].update(
                end_date="2026-04-08", end_utc="2026-04-08T23:00:00Z",
            ),
            "expected 7 days inclusive",
        ),
        (
            lambda d: d["scope"]["time_window"].update(start_utc="2026-04-02T00:00:00Z"),
            "start_utc.*must be start_date at 00:00:00Z",
        ),
        (
            lambda d: d["scope"]["time_window"].update(end_utc="2026-04-07T00:00:00Z"),
            "end_utc.*must be end_date at 23:00:00Z",
        ),
    ],
)
def test_invalid_date_range(
    tmp_path: Path, raw_settings: dict, mutation, expected_message: str
) -> None:
    mutation(raw_settings)
    with pytest.raises(ConfigValidationError, match=expected_message):
        load_settings(write_config(tmp_path, raw_settings))


# ---------------------------------------------------------------------------
# Missing required settings
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("path_to_delete", "expected_key"),
    [
        (("scope",), "scope"),
        (("sources",), "sources"),
        (("weather_variables",), "weather_variables"),
        (("processing",), "processing"),
        (("storage",), "storage"),
        (("logging",), "logging"),
        (("scope", "states"), "scope.states"),
        (("storage", "raw_dir"), "storage.raw_dir"),
        (("sources", "gfs"), "sources.gfs"),
        (("logging", "level"), "logging.level"),
        (("weather_variables", "ghi", "target_unit"), "weather_variables.ghi.target_unit"),
    ],
)
def test_missing_required_settings(
    tmp_path: Path, raw_settings: dict, path_to_delete: tuple[str, ...], expected_key: str
) -> None:
    node = raw_settings
    for part in path_to_delete[:-1]:
        node = node[part]
    del node[path_to_delete[-1]]

    with pytest.raises(ConfigValidationError, match=expected_key.replace(".", r"\.")):
        load_settings(write_config(tmp_path, raw_settings))


def test_invalid_log_level(tmp_path: Path, raw_settings: dict) -> None:
    raw_settings["logging"]["level"] = "TRACE"
    with pytest.raises(ConfigValidationError, match="logging.level"):
        load_settings(write_config(tmp_path, raw_settings))


def test_invalid_state_bbox(tmp_path: Path, raw_settings: dict) -> None:
    raw_settings["scope"]["states"][0]["bbox"]["north"] = 10.0  # below south
    with pytest.raises(ConfigValidationError, match="south < north"):
        load_settings(write_config(tmp_path, raw_settings))


# ---------------------------------------------------------------------------
# Environment variable overrides
# ---------------------------------------------------------------------------


def test_environment_variable_overrides(
    isolated_env: pytest.MonkeyPatch, raw_settings: dict
) -> None:
    isolated_env.setenv("WEATHER_RAW_DIR", "custom/raw")
    isolated_env.setenv("WEATHER_LOG_LEVEL", "DEBUG")
    isolated_env.setenv("WEATHER_START_DATE", "2026-05-10")
    isolated_env.setenv("WEATHER_END_DATE", "2026-05-16")
    isolated_env.setenv("WEATHER__SOURCES__ERA5__ENABLED", "false")
    isolated_env.setenv("WEATHER__PROCESSING__OUTPUT__FORMAT", "csv")
    isolated_env.setenv("CDS_API_KEY", "test-uid:test-key")

    settings = load_settings()

    assert settings.raw_dir == REPO_ROOT / "custom" / "raw"
    assert settings.logging["level"] == "DEBUG"
    assert settings.start_date == date(2026, 5, 10)
    assert settings.end_date == date(2026, 5, 16)
    assert settings.start_utc == datetime(2026, 5, 10, 0, 0, tzinfo=timezone.utc)
    assert settings.end_utc == datetime(2026, 5, 16, 23, 0, tzinfo=timezone.utc)
    assert settings.era5["enabled"] is False
    assert settings.section("processing")["output"]["format"] == "csv"
    assert "WEATHER_RAW_DIR" in settings.env_overrides
    assert settings.credentials["CDS_API_KEY"] == "test-uid:test-key"
    assert "CDS_API_KEY" not in settings.as_dict()
    assert "test-key" not in repr(settings)


def test_weather_states_env_filter(isolated_env: pytest.MonkeyPatch) -> None:
    isolated_env.setenv("WEATHER_STATES", "MH, Goa")
    settings = load_settings(CONFIG_PATH)
    assert settings.state_codes == ["MH", "GA"]

    isolated_env.setenv("WEATHER_STATES", "Karnataka")
    with pytest.raises(ConfigValidationError, match="unknown state"):
        load_settings(CONFIG_PATH)


def test_invalid_env_override_values(isolated_env: pytest.MonkeyPatch) -> None:
    isolated_env.setenv("WEATHER__SOURCES__ERA5__ENABLED", "maybe")
    with pytest.raises(ConfigValidationError, match="Invalid boolean"):
        load_settings(CONFIG_PATH)


def test_env_file_and_precedence(
    isolated_env: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    env_path = tmp_path / ".env"
    env_path.write_text(
        "# test env\nWEATHER_RAW_DIR=from_dotenv/raw\nCDS_API_KEY=dotenv-secret\n",
        encoding="utf-8",
    )
    settings = load_settings(CONFIG_PATH, env_file=env_path)
    assert settings.raw_dir == REPO_ROOT / "from_dotenv" / "raw"
    assert settings.get_env("CDS_API_KEY") == "dotenv-secret"

    # Process environment wins over .env.
    isolated_env.setenv("WEATHER_RAW_DIR", "from_process_env/raw")
    settings2 = load_settings(CONFIG_PATH, env_file=env_path)
    assert settings2.raw_dir == REPO_ROOT / "from_process_env" / "raw"


def test_load_env_file_missing_explicit(isolated_env: pytest.MonkeyPatch, tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="Env file not found"):
        load_env_file(tmp_path / "missing.env")


def test_invalid_processing_settings(tmp_path: Path, raw_settings: dict) -> None:
    raw_settings["processing"]["forecast_selection"]["strategy"] = "unknown"
    with pytest.raises(ConfigValidationError, match="forecast_selection.strategy"):
        load_settings(write_config(tmp_path, raw_settings))


def test_ensure_directories(tmp_path: Path, raw_settings: dict) -> None:
    raw_settings["storage"]["raw_dir"] = str(tmp_path / "raw")
    raw_settings["storage"]["processed_dir"] = str(tmp_path / "processed")
    raw_settings["storage"]["external_dir"] = str(tmp_path / "external")
    raw_settings["logging"]["log_dir"] = str(tmp_path / "logs")
    settings = load_settings(write_config(tmp_path, raw_settings))

    dirs = settings.ensure_directories()
    assert all(path.is_dir() for path in dirs.values())
