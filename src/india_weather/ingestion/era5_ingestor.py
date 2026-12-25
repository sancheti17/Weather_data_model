"""ERA5 (Copernicus CDS) ingestion - skeleton.

Purpose:
- Download hourly ERA5 single-level reanalysis for the configured bbox/window.
- Persist raw NetCDF files immutably under data/raw/era5/.
- Record request metadata (params, request id, checksum, retrieved_at) for audit.

Notes:
- Requires a CDS account and ~/.cdsapirc (or equivalent) - never committed.
- ERA5T (preliminary) may be returned for recent dates; revisions are handled
  downstream via the `version` field (see DESIGN.md).
- Implementation intentionally deferred; this module defines the interface.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping

from india_weather.utils.exceptions import IngestionError
from india_weather.utils.logging import get_logger

log = get_logger(__name__)


class ERA5Ingestor:
    """Downloads ERA5 reanalysis data for a configured scope."""

    def __init__(self, source_config: Mapping[str, Any], raw_dir: str | Path) -> None:
        self.source_config = source_config
        self.raw_dir = Path(raw_dir) / "era5"

    def fetch(self, *, state: Mapping[str, Any], start_utc: str, end_utc: str) -> Path:
        """Fetch ERA5 data for one state bbox and time window.

        Returns:
            Path to the raw downloaded file (or directory) on success.

        Raises:
            IngestionError: on download/validation failure.
        """
        raise IngestionError(
            "ERA5Ingestor.fetch() is not implemented yet. "
            "Next step: build CDS API request from config and download NetCDF."
        )
