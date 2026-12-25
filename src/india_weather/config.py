"""Configuration loader.

Reads `config/settings.yaml` and provides a small typed-ish accessor.
This keeps configuration in one place and out of code.

NOTE: This module loads settings only; it does not implement the pipeline.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from india_weather.utils.exceptions import ConfigError

DEFAULT_CONFIG_PATH = Path("config/settings.yaml")


@dataclass(frozen=True)
class Settings:
    """Container for the parsed settings.yaml."""

    raw: dict[str, Any]
    path: Path

    def section(self, name: str) -> dict[str, Any]:
        """Return a top-level config section, or raise ConfigError if missing."""
        try:
            value = self.raw[name]
        except KeyError as exc:
            raise ConfigError(f"Missing required config section: {name!r} ({self.path})") from exc
        if not isinstance(value, dict):
            raise ConfigError(f"Config section {name!r} must be a mapping ({self.path})")
        return value

    @property
    def states(self) -> list[dict[str, Any]]:
        scope = self.section("scope")
        states = scope.get("states")
        if not isinstance(states, list) or not states:
            raise ConfigError("'scope.states' must be a non-empty list")
        return states

    @property
    def time_window(self) -> dict[str, Any]:
        scope = self.section("scope")
        window = scope.get("time_window")
        if not isinstance(window, dict):
            raise ConfigError("'scope.time_window' must be a mapping")
        for key in ("start_utc", "end_utc"):
            if key not in window:
                raise ConfigError(f"'scope.time_window.{key}' is required")
        return window


def load_settings(config_path: str | Path = DEFAULT_CONFIG_PATH) -> Settings:
    """Load and minimally validate settings.yaml.

    Raises:
        ConfigError: if the file is missing or malformed.
    """
    path = Path(config_path)
    if not path.exists():
        raise ConfigError(f"Config file not found: {path.resolve()}")

    try:
        with path.open("r", encoding="utf-8") as fh:
            data = yaml.safe_load(fh) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"Invalid YAML in {path}: {exc}") from exc
    except OSError as exc:
        raise ConfigError(f"Could not read config file {path}: {exc}") from exc

    if not isinstance(data, dict):
        raise ConfigError(f"Top-level config must be a mapping: {path}")

    settings = Settings(raw=data, path=path)
    # Eagerly validate critical sections so failures are early and clear.
    settings.section("scope")
    settings.section("sources")
    settings.section("processing")
    settings.section("storage")
    settings.section("logging")
    settings.states
    settings.time_window
    return settings
