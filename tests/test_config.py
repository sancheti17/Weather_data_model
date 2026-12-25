"""Minimal smoke tests for config loading (no network, no data)."""

from pathlib import Path

from india_weather.config import load_settings


def test_load_default_settings() -> None:
    settings = load_settings(Path("config/settings.yaml"))
    names = [s["name"] for s in settings.states]
    assert names == ["Maharashtra", "Goa", "Sikkim"]
    assert settings.time_window["start_utc"].endswith("Z")
    assert settings.section("sources")["era5"]["dataset"] == "reanalysis-era5-single-levels"
