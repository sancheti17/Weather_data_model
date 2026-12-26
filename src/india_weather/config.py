"""Configuration management for the India Weather Intelligence Platform.

Loads ``config/settings.yaml``, optionally loads a ``.env`` file, applies
environment-variable overrides, and validates the complete configuration
before any other module runs.

Precedence (highest first):
    1. Process environment variables (e.g. ``WEATHER_RAW_DIR``)
    2. Values from ``.env`` (loaded without overriding process env)
    3. Values from ``settings.yaml``

Environment overrides:
    Convenience variables:
        WEATHER_CONFIG_PATH       Default config file when none is passed
        WEATHER_START_DATE        YYYY-MM-DD (recomputes start_utc)
        WEATHER_END_DATE          YYYY-MM-DD (recomputes end_utc)
        WEATHER_START_UTC         ISO-8601 UTC timestamp
        WEATHER_END_UTC           ISO-8601 UTC timestamp
        WEATHER_RAW_DIR           storage.raw_dir
        WEATHER_PROCESSED_DIR     storage.processed_dir
        WEATHER_EXTERNAL_DIR      storage.external_dir
        WEATHER_LOG_DIR           logging.log_dir
        WEATHER_LOG_LEVEL         logging.level
        WEATHER_STATES            Comma-separated state names/codes to select

    Generic nested override (any leaf key):
        WEATHER__<SECTION>__<KEY>[__<SUBKEY>...]
        Example: WEATHER__SOURCES__ERA5__ENABLED=false

    Credentials are NEVER stored in YAML. They are read from the environment /
    .env only and exposed via :attr:`Settings.credentials` and
    :meth:`Settings.get_env` (excluded from ``repr`` and ``as_dict()``).
"""

from __future__ import annotations

import copy
import os
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Mapping

import yaml

from india_weather.utils.exceptions import ConfigError

DEFAULT_CONFIG_PATH = Path("config/settings.yaml")
ENV_FILE_NAME = ".env"
ENV_PREFIX = "WEATHER_"
NESTED_ENV_PREFIX = "WEATHER__"
CONFIG_PATH_ENV = "WEATHER_CONFIG_PATH"
WINDOW_DAYS = 7

REQUIRED_SECTIONS = (
    "scope",
    "sources",
    "weather_variables",
    "processing",
    "storage",
    "logging",
)

KNOWN_CREDENTIALS = (
    "CDS_API_URL",
    "CDS_API_KEY",
    "CDSAPI_URL",
    "CDSAPI_KEY",
)

_ALLOWED_LOG_LEVELS = frozenset({"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"})

# Convenience environment variables -> dotted config path.
_ENV_ALIASES: dict[str, str] = {
    "WEATHER_START_DATE": "scope.time_window.start_date",
    "WEATHER_END_DATE": "scope.time_window.end_date",
    "WEATHER_START_UTC": "scope.time_window.start_utc",
    "WEATHER_END_UTC": "scope.time_window.end_utc",
    "WEATHER_RAW_DIR": "storage.raw_dir",
    "WEATHER_PROCESSED_DIR": "storage.processed_dir",
    "WEATHER_EXTERNAL_DIR": "storage.external_dir",
    "WEATHER_LOG_DIR": "logging.log_dir",
    "WEATHER_LOG_LEVEL": "logging.level",
}


class ConfigFileNotFoundError(ConfigError):
    """Raised when the configuration YAML file does not exist."""


class ConfigValidationError(ConfigError):
    """Raised when configuration values are missing, malformed, or inconsistent."""


# ---------------------------------------------------------------------------
# .env loading
# ---------------------------------------------------------------------------


def _parse_dotenv(text: str) -> dict[str, str]:
    """Parse standard ``KEY=VALUE`` lines from a .env file."""
    values: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if not key or not (key[0].isalpha() or key[0] == "_"):
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            quote = value[0]
            value = value[1:-1]
            if quote == '"':
                value = value.replace(r"\n", "\n")
        values[key] = value
    return values


def load_env_file(env_file: str | Path | None = None, *, override: bool = False) -> list[str]:
    """Load environment variables from a .env file into ``os.environ``.

    Args:
        env_file: Path to the .env file. Defaults to ``.env`` in the cwd.
        override: If False (default), existing process env vars are preserved.

    Returns:
        List of keys loaded from the file.

    Raises:
        ConfigError: if an explicitly given file cannot be read.
    """
    path = Path(env_file) if env_file is not None else Path(ENV_FILE_NAME)
    if not path.is_file():
        if env_file is not None:
            raise ConfigError(f"Env file not found: {path.resolve()}")
        return []
    try:
        parsed = _parse_dotenv(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ConfigError(f"Could not read env file {path}: {exc}") from exc
    for key, value in parsed.items():
        if override or key not in os.environ:
            os.environ[key] = value
    return list(parsed)


# ---------------------------------------------------------------------------
# Environment overrides
# ---------------------------------------------------------------------------


def _parse_bool(value: str, key: str) -> bool:
    lowered = value.strip().lower()
    if lowered in {"1", "true", "yes", "on"}:
        return True
    if lowered in {"0", "false", "no", "off"}:
        return False
    raise ConfigValidationError(f"Invalid boolean for {key}: {value!r}")


def _coerce_value(value: str, template: Any, key: str) -> Any:
    """Coerce an env string to the type of the existing YAML leaf, if known."""
    if isinstance(template, bool):
        return _parse_bool(value, key)
    if isinstance(template, int):
        try:
            return int(value)
        except ValueError as exc:
            raise ConfigValidationError(f"Invalid integer for {key}: {value!r}") from exc
    if isinstance(template, float):
        try:
            return float(value)
        except ValueError as exc:
            raise ConfigValidationError(f"Invalid number for {key}: {value!r}") from exc
    if isinstance(template, list) and all(isinstance(x, str) for x in template):
        return [part.strip() for part in value.split(",") if part.strip()]
    lowered = value.strip().lower()
    if lowered in {"true", "false"} and not isinstance(template, str):
        return lowered == "true"
    return value


def _get_nested(data: dict[str, Any], parts: tuple[str, ...]) -> Any:
    node: Any = data
    for part in parts:
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    return node


def _set_nested(data: dict[str, Any], parts: tuple[str, ...], value: Any) -> None:
    node = data
    for part in parts[:-1]:
        child = node.get(part)
        if not isinstance(child, dict):
            child = {}
            node[part] = child
        node = child
    node[parts[-1]] = value


def _apply_env_overrides(data: dict[str, Any]) -> tuple[dict[str, Any], dict[str, str]]:
    """Apply WEATHER__ nested overrides and WEATHER_* aliases to a config dict.

    Returns a new dict plus a mapping of applied env var names to their values.
    """
    result = copy.deepcopy(data)
    applied: dict[str, str] = {}

    # 1) Generic nested overrides: WEATHER__SECTION__KEY[__SUBKEY...]
    for env_name in sorted(os.environ):
        if not env_name.startswith(NESTED_ENV_PREFIX):
            continue
        parts = tuple(p.lower() for p in env_name[len(NESTED_ENV_PREFIX) :].split("__") if p)
        if len(parts) < 2:
            continue
        env_value = os.environ[env_name]
        template = _get_nested(result, parts)
        _set_nested(result, parts, _coerce_value(env_value, template, env_name))
        applied[env_name] = env_value

    # 2) Convenience aliases (take precedence over generic overrides).
    for env_name, dotted_path in _ENV_ALIASES.items():
        if env_name not in os.environ:
            continue
        parts = tuple(dotted_path.split("."))
        env_value = os.environ[env_name]
        template = _get_nested(result, parts)
        _set_nested(result, parts, _coerce_value(env_value, template, env_name))
        applied[env_name] = env_value

    # 3) Keep dates and UTC timestamps consistent when only one form is overridden.
    window = result.get("scope", {}).get("time_window", {})
    if isinstance(window, dict):
        date_changed = "WEATHER_START_DATE" in applied or "WEATHER_END_DATE" in applied
        utc_changed = "WEATHER_START_UTC" in applied or "WEATHER_END_UTC" in applied
        if date_changed and not utc_changed:
            start_date = str(window.get("start_date", ""))
            end_date = str(window.get("end_date", ""))
            if _is_iso_date(start_date):
                window["start_utc"] = f"{start_date}T00:00:00Z"
            if _is_iso_date(end_date):
                window["end_utc"] = f"{end_date}T23:00:00Z"
        elif utc_changed and not date_changed:
            try:
                if "start_utc" in window:
                    window["start_date"] = _parse_utc(
                        window["start_utc"], "scope.time_window.start_utc"
                    ).date().isoformat()
                if "end_utc" in window:
                    window["end_date"] = _parse_utc(
                        window["end_utc"], "scope.time_window.end_utc"
                    ).date().isoformat()
            except ConfigValidationError:
                # Validation will report the invalid timestamp clearly below.
                pass

    # 4) Optional state selection: WEATHER_STATES=MH,GA or Maharashtra,Goa
    if "WEATHER_STATES" in os.environ:
        applied["WEATHER_STATES"] = os.environ["WEATHER_STATES"]
        tokens = [t.strip() for t in applied["WEATHER_STATES"].split(",") if t.strip()]
        states = result.get("scope", {}).get("states", [])
        if not isinstance(states, list):
            raise ConfigValidationError("'scope.states' must be a list before applying WEATHER_STATES")
        selected: list[dict[str, Any]] = []
        for token in tokens:
            matches = [
                s for s in states
                if isinstance(s, dict)
                and (
                    str(s.get("code", "")).upper() == token.upper()
                    or str(s.get("name", "")).lower() == token.lower()
                )
            ]
            if not matches:
                raise ConfigValidationError(
                    f"WEATHER_STATES contains unknown state {token!r}"
                )
            selected.extend(matches)
        # Deduplicate while preserving YAML order.
        wanted_codes = {str(s.get("code", "")).upper() for s in selected}
        result["scope"]["states"] = [
            s for s in states
            if isinstance(s, dict) and str(s.get("code", "")).upper() in wanted_codes
        ]

    return result, applied


# ---------------------------------------------------------------------------
# Validation helpers
# ---------------------------------------------------------------------------


def _is_iso_date(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def _parse_utc(value: Any, field_name: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise ConfigValidationError(f"'{field_name}' must be an ISO-8601 UTC timestamp string")
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ConfigValidationError(
            f"'{field_name}' is not a valid ISO-8601 timestamp: {value!r}"
        ) from exc
    if dt.tzinfo is None or dt.utcoffset() != timezone.utc.utcoffset(None):
        raise ConfigValidationError(f"'{field_name}' must be in UTC (Z or +00:00)")
    return dt


def _require_str(data: Mapping[str, Any], key: str, context: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ConfigValidationError(f"Missing or invalid '{context}.{key}' (non-empty string required)")
    return value.strip()


def _require_bool(data: Mapping[str, Any], key: str, context: str) -> bool:
    value = data.get(key)
    if not isinstance(value, bool):
        raise ConfigValidationError(f"Missing or invalid '{context}.{key}' (boolean required)")
    return value


def _require_positive_number(data: Mapping[str, Any], key: str, context: str) -> float:
    value = data.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        raise ConfigValidationError(f"Missing or invalid '{context}.{key}' (positive number required)")
    return float(value)


def _require_nonneg_int(data: Mapping[str, Any], key: str, context: str) -> int:
    value = data.get(key)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ConfigValidationError(f"Missing or invalid '{context}.{key}' (non-negative integer required)")
    return value


def _validate_scope(raw: Mapping[str, Any]) -> None:
    scope = raw["scope"]
    if not isinstance(scope, dict):
        raise ConfigValidationError("'scope' must be a mapping")

    states = scope.get("states")
    if not isinstance(states, list) or not states:
        raise ConfigValidationError("'scope.states' must be a non-empty list")
    seen_names: set[str] = set()
    seen_codes: set[str] = set()
    for idx, state in enumerate(states):
        ctx = f"scope.states[{idx}]"
        if not isinstance(state, dict):
            raise ConfigValidationError(f"'{ctx}' must be a mapping")
        name = _require_str(state, "name", ctx)
        code = _require_str(state, "code", ctx)
        _require_str(state, "lgd_state_code", ctx)
        if name.lower() in seen_names or code.upper() in seen_codes:
            raise ConfigValidationError(f"Duplicate state name or code in '{ctx}': {name}/{code}")
        seen_names.add(name.lower())
        seen_codes.add(code.upper())
        bbox = state.get("bbox")
        if not isinstance(bbox, dict):
            raise ConfigValidationError(f"'{ctx}.bbox' must be a mapping")
        bounds = {}
        for side in ("north", "south", "east", "west"):
            val = bbox.get(side)
            if isinstance(val, bool) or not isinstance(val, (int, float)):
                raise ConfigValidationError(f"'{ctx}.bbox.{side}' must be a number")
            bounds[side] = float(val)
        if not (-90 <= bounds["south"] < bounds["north"] <= 90):
            raise ConfigValidationError(f"'{ctx}.bbox' requires -90 <= south < north <= 90")
        if not (-180 <= bounds["west"] < bounds["east"] <= 180):
            raise ConfigValidationError(f"'{ctx}.bbox' requires -180 <= west < east <= 180")

    window = scope.get("time_window")
    if not isinstance(window, dict):
        raise ConfigValidationError("'scope.time_window' must be a mapping")
    start_date_str = _require_str(window, "start_date", "scope.time_window")
    end_date_str = _require_str(window, "end_date", "scope.time_window")
    if not _is_iso_date(start_date_str) or not _is_iso_date(end_date_str):
        raise ConfigValidationError(
            "'scope.time_window.start_date' / 'end_date' must be YYYY-MM-DD dates"
        )
    start_date = date.fromisoformat(start_date_str)
    end_date = date.fromisoformat(end_date_str)
    if start_date > end_date:
        raise ConfigValidationError(
            f"Invalid date range: start_date ({start_date}) is after end_date ({end_date})"
        )
    if (end_date - start_date).days + 1 != WINDOW_DAYS:
        raise ConfigValidationError(
            f"Invalid date range: expected {WINDOW_DAYS} days inclusive, got "
            f"{(end_date - start_date).days + 1}"
        )

    start_utc = _parse_utc(window.get("start_utc"), "scope.time_window.start_utc")
    end_utc = _parse_utc(window.get("end_utc"), "scope.time_window.end_utc")
    if start_utc > end_utc:
        raise ConfigValidationError(
            f"Invalid UTC range: start_utc ({start_utc}) is after end_utc ({end_utc})"
        )
    expected_start = datetime(start_date.year, start_date.month, start_date.day, tzinfo=timezone.utc)
    expected_end = datetime(end_date.year, end_date.month, end_date.day, 23, 0, 0, tzinfo=timezone.utc)
    if start_utc != expected_start:
        raise ConfigValidationError(
            "'scope.time_window.start_utc' must be start_date at 00:00:00Z"
        )
    if end_utc != expected_end:
        raise ConfigValidationError(
            "'scope.time_window.end_utc' must be end_date at 23:00:00Z"
        )
    if window.get("frequency", "1h") != "1h":
        raise ConfigValidationError("'scope.time_window.frequency' must be '1h'")


def _validate_sources(raw: Mapping[str, Any]) -> None:
    sources = raw["sources"]
    if not isinstance(sources, dict):
        raise ConfigValidationError("'sources' must be a mapping")

    era5 = sources.get("era5")
    if not isinstance(era5, dict):
        raise ConfigValidationError("'sources.era5' is required and must be a mapping")
    _require_bool(era5, "enabled", "sources.era5")
    _require_str(era5, "provider", "sources.era5")
    _require_str(era5, "dataset", "sources.era5")
    if era5.get("format") != "netcdf":
        raise ConfigValidationError("'sources.era5.format' must be 'netcdf'")
    _require_positive_number(era5, "grid_resolution_deg", "sources.era5")
    era5_vars = era5.get("variables")
    if not isinstance(era5_vars, list) or not era5_vars or not all(
        isinstance(v, str) and v.strip() for v in era5_vars
    ):
        raise ConfigValidationError("'sources.era5.variables' must be a non-empty list of strings")
    policy = era5.get("revision_policy")
    if not isinstance(policy, dict):
        raise ConfigValidationError("'sources.era5.revision_policy' must be a mapping")
    preliminary = _require_str(policy, "preliminary_label", "sources.era5.revision_policy")
    final = _require_str(policy, "final_label", "sources.era5.revision_policy")
    if policy.get("prefer") not in (preliminary, final):
        raise ConfigValidationError(
            "'sources.era5.revision_policy.prefer' must match preliminary_label or final_label"
        )

    gfs = sources.get("gfs")
    if not isinstance(gfs, dict):
        raise ConfigValidationError("'sources.gfs' is required and must be a mapping")
    _require_bool(gfs, "enabled", "sources.gfs")
    _require_str(gfs, "provider", "sources.gfs")
    _require_str(gfs, "product", "sources.gfs")
    if gfs.get("format") != "grib2":
        raise ConfigValidationError("'sources.gfs.format' must be 'grib2'")
    _require_positive_number(gfs, "grid_resolution_deg", "sources.gfs")
    cycles = gfs.get("cycles_utc")
    if not isinstance(cycles, list) or not cycles or any(
        isinstance(c, bool) or not isinstance(c, int) or not (0 <= c <= 23) for c in cycles
    ):
        raise ConfigValidationError("'sources.gfs.cycles_utc' must be a non-empty list of hours 0-23")
    hours = gfs.get("forecast_hours")
    if not isinstance(hours, dict):
        raise ConfigValidationError("'sources.gfs.forecast_hours' must be a mapping")
    h_start = _require_nonneg_int(hours, "start", "sources.gfs.forecast_hours")
    h_end = _require_nonneg_int(hours, "end", "sources.gfs.forecast_hours")
    h_step = _require_positive_number(hours, "step", "sources.gfs.forecast_hours")
    if h_end <= h_start:
        raise ConfigValidationError("'sources.gfs.forecast_hours.end' must exceed 'start'")
    gfs_vars = gfs.get("variables")
    if not isinstance(gfs_vars, list) or not gfs_vars:
        raise ConfigValidationError("'sources.gfs.variables' must be a non-empty list")
    for idx, var in enumerate(gfs_vars):
        if not isinstance(var, dict):
            raise ConfigValidationError(f"'sources.gfs.variables[{idx}]' must be a mapping")
        _require_str(var, "name", f"sources.gfs.variables[{idx}]")
        _require_str(var, "level", f"sources.gfs.variables[{idx}]")
    endpoints = gfs.get("endpoints")
    if not isinstance(endpoints, dict):
        raise ConfigValidationError("'sources.gfs.endpoints' must be a mapping")
    nomads = _require_str(endpoints, "nomads_filter", "sources.gfs.endpoints")
    if not nomads.startswith(("https://", "http://")):
        raise ConfigValidationError("'sources.gfs.endpoints.nomads_filter' must be an http(s) URL")
    _require_str(endpoints, "aws_s3_bucket", "sources.gfs.endpoints")


def _validate_weather_variables(raw: Mapping[str, Any]) -> None:
    variables = raw["weather_variables"]
    if not isinstance(variables, dict) or not variables:
        raise ConfigValidationError("'weather_variables' must be a non-empty mapping")

    era5_available = set(raw["sources"]["era5"]["variables"])
    gfs_available = {v["name"] for v in raw["sources"]["gfs"]["variables"]}

    for name, spec in variables.items():
        ctx = f"weather_variables.{name}"
        if not isinstance(spec, dict):
            raise ConfigValidationError(f"'{ctx}' must be a mapping")
        _require_str(spec, "target_unit", ctx)
        era5_fields = spec.get("era5")
        gfs_fields = spec.get("gfs")
        if not era5_fields and not gfs_fields:
            raise ConfigValidationError(f"'{ctx}' must map at least one of era5 / gfs")
        for source_key, fields, available in (
            ("era5", era5_fields, era5_available),
            ("gfs", gfs_fields, gfs_available),
        ):
            if not fields:
                continue
            names = [fields] if isinstance(fields, str) else fields
            if not isinstance(names, list) or not all(isinstance(n, str) and n.strip() for n in names):
                raise ConfigValidationError(f"'{ctx}.{source_key}' must be a variable name or list of names")
            missing = [n for n in names if n not in available]
            if missing:
                raise ConfigValidationError(
                    f"'{ctx}.{source_key}' references unknown source variables: {missing}"
                )


def _validate_processing(raw: Mapping[str, Any]) -> None:
    processing = raw["processing"]
    aggregation = processing.get("aggregation")
    if not isinstance(aggregation, dict):
        raise ConfigValidationError("'processing.aggregation' must be a mapping")
    if aggregation.get("method") not in ("area_weighted", "nearest"):
        raise ConfigValidationError("'processing.aggregation.method' must be 'area_weighted' or 'nearest'")
    _require_bool(aggregation, "nearest_fallback", "processing.aggregation")
    coverage = aggregation.get("min_coverage_fraction")
    if isinstance(coverage, bool) or not isinstance(coverage, (int, float)) or not (0 <= coverage <= 1):
        raise ConfigValidationError("'processing.aggregation.min_coverage_fraction' must be between 0 and 1")
    if aggregation.get("wind_aggregation") != "vector_mean":
        raise ConfigValidationError("'processing.aggregation.wind_aggregation' must be 'vector_mean'")
    for key in ("low_coverage_threshold",):
        if key in aggregation:
            value = aggregation[key]
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not (0 <= value <= 1):
                raise ConfigValidationError(f"'processing.aggregation.{key}' must be between 0 and 1")
    if "nearest_fallback_max_distance_km" in aggregation:
        value = aggregation["nearest_fallback_max_distance_km"]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
            raise ConfigValidationError(
                "'processing.aggregation.nearest_fallback_max_distance_km' must be positive"
            )

    forecast = processing.get("forecast_selection")
    if not isinstance(forecast, dict):
        raise ConfigValidationError("'processing.forecast_selection' must be a mapping")
    if forecast.get("strategy") not in ("latest_as_of", "fixed_lead"):
        raise ConfigValidationError(
            "'processing.forecast_selection.strategy' must be 'latest_as_of' or 'fixed_lead'"
        )
    _require_positive_number(forecast, "fixed_lead_hours", "processing.forecast_selection")

    reanalysis = processing.get("reanalysis_selection")
    if not isinstance(reanalysis, dict):
        raise ConfigValidationError("'processing.reanalysis_selection' must be a mapping")
    prefer = _require_str(reanalysis, "prefer", "processing.reanalysis_selection")
    allowed_prefer = {
        raw["sources"]["era5"]["revision_policy"]["preliminary_label"],
        raw["sources"]["era5"]["revision_policy"]["final_label"],
        "era5_final",
    }
    if prefer not in allowed_prefer:
        raise ConfigValidationError(
            f"'processing.reanalysis_selection.prefer' must be one of {sorted(allowed_prefer)}"
        )

    output = processing.get("output")
    if not isinstance(output, dict):
        raise ConfigValidationError("'processing.output' must be a mapping")
    if output.get("format") not in ("parquet", "csv"):
        raise ConfigValidationError("'processing.output.format' must be 'parquet' or 'csv'")
    partitions = output.get("partition_by")
    if not isinstance(partitions, list) or not all(isinstance(p, str) and p.strip() for p in partitions):
        raise ConfigValidationError("'processing.output.partition_by' must be a list of strings")


def _validate_storage(raw: Mapping[str, Any]) -> None:
    storage = raw["storage"]
    if not isinstance(storage, dict):
        raise ConfigValidationError("'storage' must be a mapping")
    for key in ("raw_dir", "processed_dir", "external_dir"):
        _require_str(storage, key, "storage")


def _validate_logging(raw: Mapping[str, Any]) -> None:
    logging_cfg = raw["logging"]
    if not isinstance(logging_cfg, dict):
        raise ConfigValidationError("'logging' must be a mapping")
    level = _require_str(logging_cfg, "level", "logging").upper()
    if level not in _ALLOWED_LOG_LEVELS:
        raise ConfigValidationError(
            f"'logging.level' must be one of {sorted(_ALLOWED_LOG_LEVELS)}, got {level!r}"
        )
    logging_cfg["level"] = level
    _require_str(logging_cfg, "log_dir", "logging")
    _require_str(logging_cfg, "file_name", "logging")
    rotate = logging_cfg.get("rotate_mb")
    if isinstance(rotate, bool) or not isinstance(rotate, (int, float)) or rotate <= 0:
        raise ConfigValidationError("'logging.rotate_mb' must be a positive number")
    _require_nonneg_int(logging_cfg, "backup_count", "logging")
    _require_bool(logging_cfg, "console", "logging")


def validate_settings(raw: Any, path: Path | None = None) -> None:
    """Validate a parsed configuration mapping in place.

    Raises:
        ConfigValidationError: if any required value is missing or invalid.
    """
    if not isinstance(raw, dict):
        raise ConfigValidationError(f"Top-level config must be a YAML mapping ({path})")
    for section in REQUIRED_SECTIONS:
        if section not in raw:
            raise ConfigValidationError(f"Missing required config section: {section!r}")
        if not isinstance(raw[section], dict):
            raise ConfigValidationError(f"Config section {section!r} must be a mapping")
    _validate_scope(raw)
    _validate_sources(raw)
    _validate_weather_variables(raw)
    _validate_processing(raw)
    _validate_storage(raw)
    _validate_logging(raw)

    if "geography" in raw and not isinstance(raw["geography"], dict):
        raise ConfigValidationError("'geography' must be a mapping when present")
    if "project" in raw and not isinstance(raw["project"], dict):
        raise ConfigValidationError("'project' must be a mapping when present")


# ---------------------------------------------------------------------------
# Public settings interface
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Settings:
    """Validated configuration container with typed accessors.

    Existing simple accessors (``raw``, ``path``, ``section()``, ``states``,
    ``time_window``) are preserved for backward compatibility with existing
    pipeline and ingestion modules.
    """

    raw: dict[str, Any]
    path: Path
    project_root: Path = Path(".")
    env_overrides: Mapping[str, str] = field(default_factory=dict, repr=False)
    credentials: Mapping[str, str] = field(default_factory=dict, repr=False)

    def section(self, name: str) -> dict[str, Any]:
        """Return a top-level config section, or raise ConfigError if missing."""
        try:
            value = self.raw[name]
        except KeyError as exc:
            raise ConfigError(f"Missing required config section: {name!r} ({self.path})") from exc
        if not isinstance(value, dict):
            raise ConfigError(f"Config section {name!r} must be a mapping ({self.path})")
        return value

    def resolve_path(self, value: str | Path) -> Path:
        """Resolve a configured path against the project root."""
        path = Path(value)
        return path if path.is_absolute() else (self.project_root / path).resolve()

    # -- Scope ------------------------------------------------------------
    @property
    def states(self) -> list[dict[str, Any]]:
        states = self.section("scope")["states"]
        if not isinstance(states, list) or not states:
            raise ConfigValidationError("'scope.states' must be a non-empty list")
        return states

    @property
    def state_codes(self) -> list[str]:
        return [str(s["code"]).upper() for s in self.states]

    @property
    def time_window(self) -> dict[str, Any]:
        window = self.section("scope")["time_window"]
        if not isinstance(window, dict):
            raise ConfigValidationError("'scope.time_window' must be a mapping")
        return window

    @property
    def start_date(self) -> date:
        return date.fromisoformat(str(self.time_window["start_date"]))

    @property
    def end_date(self) -> date:
        return date.fromisoformat(str(self.time_window["end_date"]))

    @property
    def start_utc(self) -> datetime:
        return _parse_utc(self.time_window["start_utc"], "scope.time_window.start_utc")

    @property
    def end_utc(self) -> datetime:
        return _parse_utc(self.time_window["end_utc"], "scope.time_window.end_utc")

    @property
    def expected_hours(self) -> int:
        """Number of inclusive hourly timestamps in the configured window."""
        return int((self.end_utc - self.start_utc).total_seconds() // 3600) + 1

    # -- Sources & target model -------------------------------------------
    @property
    def sources(self) -> dict[str, Any]:
        return self.section("sources")

    @property
    def era5(self) -> dict[str, Any]:
        return self.sources["era5"]

    @property
    def gfs(self) -> dict[str, Any]:
        return self.sources["gfs"]

    @property
    def weather_variables(self) -> dict[str, Any]:
        return self.section("weather_variables")

    # -- Storage ----------------------------------------------------------
    @property
    def storage(self) -> dict[str, Any]:
        return self.section("storage")

    @property
    def raw_dir(self) -> Path:
        return self.resolve_path(self.storage["raw_dir"])

    @property
    def processed_dir(self) -> Path:
        return self.resolve_path(self.storage["processed_dir"])

    @property
    def external_dir(self) -> Path:
        return self.resolve_path(self.storage["external_dir"])

    def ensure_directories(self) -> dict[str, Path]:
        """Create configured data/log directories and return their paths."""
        dirs = {
            "raw": self.raw_dir,
            "processed": self.processed_dir,
            "external": self.external_dir,
            "logs": self.log_dir,
        }
        for path in dirs.values():
            path.mkdir(parents=True, exist_ok=True)
        return dirs

    # -- Logging ----------------------------------------------------------
    @property
    def logging(self) -> dict[str, Any]:
        return self.section("logging")

    @property
    def log_dir(self) -> Path:
        return self.resolve_path(self.logging["log_dir"])

    @property
    def log_file(self) -> Path:
        return self.log_dir / self.logging["file_name"]

    # -- Environment / credentials ----------------------------------------
    def get_env(self, name: str, default: str | None = None) -> str | None:
        """Read a runtime environment variable (e.g. a credential)."""
        return os.environ.get(name, default)

    def as_dict(self) -> dict[str, Any]:
        """Return a deep copy of the non-secret configuration."""
        return copy.deepcopy(self.raw)


def load_settings(
    config_path: str | Path | None = None,
    *,
    env_file: str | Path | None = None,
    load_dotenv: bool = True,
) -> Settings:
    """Load, override, and validate ``settings.yaml``.

    Args:
        config_path: Path to the YAML file. Defaults to ``WEATHER_CONFIG_PATH``
            or ``config/settings.yaml``.
        env_file: Optional explicit ``.env`` path. When omitted, ``.env`` is
            looked up in the cwd and next to the config's project root.
        load_dotenv: Set False to skip reading any ``.env`` file.

    Returns:
        Validated :class:`Settings` instance.

    Raises:
        ConfigFileNotFoundError: if the YAML file does not exist.
        ConfigValidationError: if any setting is missing or invalid.
        ConfigError: if the YAML or env file cannot be read/parsed.
    """
    if load_dotenv:
        if env_file is not None:
            load_env_file(env_file)
        else:
            load_env_file()

    path = Path(config_path) if config_path is not None else Path(
        os.environ.get(CONFIG_PATH_ENV, str(DEFAULT_CONFIG_PATH))
    )
    if not path.is_file():
        raise ConfigFileNotFoundError(f"Config file not found: {path.resolve()}")

    resolved = path.resolve()
    project_root = (
        resolved.parent.parent if resolved.parent.name == "config" else resolved.parent
    )
    if load_dotenv and env_file is None and (project_root / ENV_FILE_NAME).is_file():
        load_env_file(project_root / ENV_FILE_NAME)

    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"Invalid YAML in {path}: {exc}") from exc
    except OSError as exc:
        raise ConfigError(f"Could not read config file {path}: {exc}") from exc

    if not isinstance(data, dict):
        raise ConfigValidationError(f"Top-level config must be a YAML mapping: {path}")

    overridden, applied = _apply_env_overrides(data)
    validate_settings(overridden, path)
    credentials = {
        name: os.environ[name]
        for name in KNOWN_CREDENTIALS
        if os.environ.get(name)
    }
    return Settings(
        raw=overridden,
        path=resolved,
        project_root=project_root,
        env_overrides=applied,
        credentials=credentials,
    )
