"""Pipeline entry-point (orchestration only) - skeleton.

This module will eventually wire config -> ingestion -> normalization ->
aggregation -> selection views. It is intentionally NOT implemented yet.

Running it now gives a clear "not implemented" message rather than doing
partial or unsafe work.
"""

from __future__ import annotations

from pathlib import Path

from india_weather.config import DEFAULT_CONFIG_PATH, load_settings
from india_weather.utils.logging import get_logger, setup_logging

log = get_logger(__name__)


def run(config_path: str | Path = DEFAULT_CONFIG_PATH) -> None:
    """Load config, set up logging, and (later) run the end-to-end pipeline."""
    settings = load_settings(config_path)
    setup_logging(settings.section("logging"))
    log.info("Loaded config: %s", settings.path)
    log.info("States in scope: %s", [s["name"] for s in settings.states])
    log.info("Time window: %s", settings.time_window)
    log.info("Pipeline is scaffolded but not implemented yet. See DESIGN.md / README.md.")


if __name__ == "__main__":
    run()
