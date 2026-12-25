"""Logging setup for console + rotating file output.

Usage:
    from india_weather.utils.logging import setup_logging, get_logger
    setup_logging()                      # once, at program entry
    log = get_logger(__name__)
    log.info("message")
"""

from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Mapping

_DEFAULT_LOG_DIR = Path("logs")
_DEFAULT_LOG_FILE = "india_weather.log"
_DEFAULT_FORMAT = "%(asctime)s | %(levelname)s | %(name)s | %(message)s"
_DEFAULT_DATEFMT = "%Y-%m-%dT%H:%M:%S%z"


def setup_logging(
    config: Mapping[str, Any] | None = None,
    *,
    base_dir: Path | None = None,
) -> None:
    """Configure root logging once.

    Args:
        config: The `logging` section from settings.yaml (optional). When
            omitted, sensible defaults are used so the package works locally
            without a config file.
        base_dir: Project root used to resolve relative log_dir. Defaults to
            the current working directory.
    """
    cfg = dict(config or {})
    level_name = str(cfg.get("level", "INFO")).upper()
    level = getattr(logging, level_name, logging.INFO)
    log_dir = Path(cfg.get("log_dir", _DEFAULT_LOG_DIR))
    if base_dir is not None and not log_dir.is_absolute():
        log_dir = base_dir / log_dir
    log_dir.mkdir(parents=True, exist_ok=True)

    log_file = log_dir / str(cfg.get("file_name", _DEFAULT_LOG_FILE))
    rotate_mb = int(cfg.get("rotate_mb", 10))
    backup_count = int(cfg.get("backup_count", 5))
    console = bool(cfg.get("console", True))

    root = logging.getLogger()
    if root.handlers:
        # Avoid duplicate handlers when setup_logging() is called twice.
        return

    root.setLevel(level)
    formatter = logging.Formatter(_DEFAULT_FORMAT, datefmt=_DEFAULT_DATEFMT)

    file_handler = RotatingFileHandler(
        log_file,
        maxBytes=rotate_mb * 1024 * 1024,
        backupCount=backup_count,
        encoding="utf-8",
    )
    file_handler.setLevel(level)
    file_handler.setFormatter(formatter)
    root.addHandler(file_handler)

    if console:
        stream_handler = logging.StreamHandler()
        stream_handler.setLevel(level)
        stream_handler.setFormatter(formatter)
        root.addHandler(stream_handler)

    # Quiet noisy third-party loggers by default.
    for noisy in ("urllib3", "botocore", "cdsapi", "cfgrib"):
        logging.getLogger(noisy).setLevel(max(level, logging.WARNING))


def get_logger(name: str) -> logging.Logger:
    """Return a module-scoped logger."""
    return logging.getLogger(name)
