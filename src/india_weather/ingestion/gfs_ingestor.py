"""NOAA GFS 0.25-degree forecast ingestion - skeleton.

Purpose:
- Download GFS GRIB2 forecast files for configured cycles (00/06/12/18 UTC)
  and hourly steps covering the 7-day window.
- Persist raw GRIB2 files immutably under data/raw/gfs/run=<YYYYMMDDHH>/.
- Capture run_time_utc (cycle) so "forecast at the time" can be reconstructed.

Notes:
- Public sources: NOMADS GRIB filter or AWS Open Data (noaa-gfs-bdp-pds).
- Each run is immutable; overlapping valid hours across runs are kept by design.
- Implementation intentionally deferred; this module defines the interface.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping

from india_weather.utils.exceptions import IngestionError
from india_weather.utils.logging import get_logger

log = get_logger(__name__)


class GFSIngestor:
    """Downloads GFS forecast data for configured runs and forecast steps."""

    def __init__(self, source_config: Mapping[str, Any], raw_dir: str | Path) -> None:
        self.source_config = source_config
        self.raw_dir = Path(raw_dir) / "gfs"

    def fetch_run(self, *, run_time_utc: str, state: Mapping[str, Any]) -> Path:
        """Fetch one GFS run (all required forecast steps) for a state bbox.

        Args:
            run_time_utc: Forecast cycle timestamp, e.g. '2026-04-01T00:00:00Z'.
            state: State config dict (includes bbox).

        Returns:
            Path to the run directory containing raw GRIB2 files.

        Raises:
            IngestionError: on download/validation failure.
        """
        raise IngestionError(
            "GFSIngestor.fetch_run() is not implemented yet. "
            "Next step: build NOMADS/S3 requests per variable/step and download GRIB2."
        )
