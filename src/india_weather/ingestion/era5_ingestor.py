"""ERA5 hourly single-level ingestion from the Copernicus Climate Data Store.

Purpose:
    Download hourly ERA5 reanalysis for the configured state bounding boxes and
    seven-day UTC window, and persist original NetCDF files immutably in the
    Bronze layer (``data/raw/era5/single_levels/...``) with audit metadata.

Official CDS API:
    Dataset identifier: ``reanalysis-era5-single-levels``
    Documentation: https://cds.climate.copernicus.eu/datasets/reanalysis-era5-single-levels
    Client: ``pip install "cdsapi>=0.7.2"``

Credentials (NEVER hardcoded or committed):
    ``cdsapi.Client()`` reads ``~/.cdsapirc`` or ``CDSAPI_URL`` / ``CDSAPI_KEY``
    (also ``CDS_API_URL`` / ``CDS_API_KEY`` via ``india_weather.config``).
    See ``docs/ERA5_INGESTION.md`` for setup.

ERA5 vs ERA5T revision behaviour:
    - CDS serves recent dates (roughly the last 5 days) as **ERA5T**, a
      preliminary near-real-time reanalysis. ERA5T values can change when the
      final ERA5 production run replaces them ~2-3 months later.
    - Requests to ``reanalysis-era5-single-levels`` with
      ``product_type="reanalysis"`` automatically return ERA5T for dates where
      final ERA5 is not yet available; there is no request flag to force final
      ERA5 for those dates.
    - This module tags every Bronze file as ``era5t`` or ``era5_final`` using
      NetCDF global attributes when available, otherwise a documented date-age
      heuristic (``final_lag_days`` / ``preliminary_lag_days``), and records
      ``version_source`` in the sidecar. Nothing is overwritten: when a final
      ERA5 revision is ingested later, it gets a different request fingerprint
      and stays alongside the preliminary file so downstream selection
      (``processing.reanalysis_selection.prefer = era5_final``) can choose it.
    - Missing or incomplete variables are NEVER fabricated: validation fails
      loudly with ``IngestionError`` listing the absent fields.
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import re
import shutil
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from india_weather.utils.exceptions import IngestionError
from india_weather.utils.logging import get_logger

log = get_logger(__name__)

ERA5_DATASET = "reanalysis-era5-single-levels"
CDS_API_URL = "https://cds.climate.copernicus.eu/api"
CDS_AREA_ORDER = ("north", "west", "south", "east")

# Official CDS names for the required hourly single-level variables.
REQUIRED_ERA5_VARIABLES: tuple[str, ...] = (
    "2m_temperature",
    "2m_dewpoint_temperature",
    "10m_u_component_of_wind",
    "10m_v_component_of_wind",
    "100m_u_component_of_wind",
    "100m_v_component_of_wind",
    "total_precipitation",
    "total_cloud_cover",
    "surface_solar_radiation_downwards",
)

DEFAULT_INGESTION: dict[str, Any] = {
    "chunk_by_day": True,
    "max_retries": 4,
    "backoff_seconds": 5.0,
    "backoff_multiplier": 2.0,
    "max_backoff_seconds": 60.0,
    "validate_netcdf_variables": True,
    "final_lag_days": 90,
    "preliminary_lag_days": 5,
    "max_window_days": 7,
}

# NetCDF classic (CDF-1/2) and NetCDF-4 / HDF5 signatures.
_NETCDF_MAGIC = (b"CDF\x01", b"CDF\x02", b"\x89HDF\r\n\x1a\n")
_RETRYABLE_HTTP = frozenset({408, 429, 500, 502, 503, 504})
_STATUS_RE = re.compile(r"\b([45]\d{2})\b")


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _parse_utc(value: str | datetime) -> datetime:
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise IngestionError("Empty UTC timestamp")
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError as exc:
            raise IngestionError(f"Invalid ISO-8601 UTC timestamp: {value!r}") from exc
    else:
        raise IngestionError(f"Expected ISO-8601 string or datetime, got {type(value).__name__}")

    if dt.tzinfo is None or dt.utcoffset() != timezone.utc.utcoffset(None):
        raise IngestionError(f"Timestamp must be UTC (Z or +00:00): {value!r}")
    return dt


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _slug(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "_", value.strip()).strip("_") or "unknown"


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _http_status(exc: BaseException) -> int | None:
    status = getattr(exc, "status_code", None) or getattr(exc, "status", None)
    if isinstance(status, int):
        return status
    match = _STATUS_RE.search(str(exc))
    return int(match.group(1)) if match else None


def _is_retryable(exc: BaseException) -> bool:
    status = _http_status(exc)
    if status is not None:
        return status in _RETRYABLE_HTTP or status >= 500
    retryable_names = {
        "ConnectionError", "TimeoutError", "ReadTimeout", "ConnectTimeout",
        "RequestException", "HTTPError", "ChunkedEncodingError", "OSError",
    }
    if type(exc).__name__ in retryable_names:
        return True
    message = str(exc).lower()
    return any(
        token in message
        for token in ("timed out", "timeout", "connection", "temporarily unavailable",
                      "service unavailable", "too many requests", "rate limit",
                      "queue", "server error", "502", "503", "504")
    )


def _valid_credential(value: str | None) -> bool:
    if not value:
        return False
    lowered = value.upper()
    return not any(token in lowered for token in ("YOUR_", "CHANGE_ME", "REPLACE_ME", "<"))


def _has_cds_credentials() -> bool:
    pairs = (("CDSAPI_URL", "CDSAPI_KEY"), ("CDS_API_URL", "CDS_API_KEY"))
    if any(all(_valid_credential(os.environ.get(k)) for k in pair) for pair in pairs):
        return True
    return (Path.home() / ".cdsapirc").is_file()


def _open_netcdf(path: Path) -> Any:
    """Open a NetCDF file with xarray if installed; return None otherwise."""
    try:
        import xarray as xr
    except ImportError:
        return None
    return xr.open_dataset(path, engine="netcdf4")


# ---------------------------------------------------------------------------
# Ingestor
# ---------------------------------------------------------------------------


class ERA5Ingestor:
    """Downloads ERA5 hourly single-level data into the Bronze layer.

    ``fetch()`` performs one CDS request (one state bbox, one time window) and
    returns the immutable NetCDF path. ``ingest_all()`` orchestrates all
    configured states and either the full window or one day per request.
    """

    def __init__(
        self,
        source_config: Mapping[str, Any],
        raw_dir: str | Path,
        *,
        client: Any | None = None,
        settings: Any | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self.source_config = dict(source_config)
        self.raw_dir = Path(raw_dir) / "era5"
        self.bronze_dir = self.raw_dir / "single_levels"
        self.settings = settings
        self.ingestion_cfg: dict[str, Any] = {
            **DEFAULT_INGESTION,
            **{k: v for k, v in self.source_config.get("ingestion", {}).items() if v is not None},
        }
        self._client = client
        self._sleep = sleep_fn
        self._now = now_fn or (lambda: datetime.now(timezone.utc))
        self.summary: dict[str, Any] = {}

        dataset = self.source_config.get("dataset", ERA5_DATASET)
        if dataset != ERA5_DATASET:
            raise IngestionError(
                f"Unsupported ERA5 dataset {dataset!r}; expected {ERA5_DATASET!r}"
            )

    # -- Configuration & credentials ---------------------------------------

    def _get_client(self) -> Any:
        if self._client is not None:
            return self._client
        if not _has_cds_credentials():
            raise IngestionError(
                "CDS credentials not found. Configure ~/.cdsapirc or set CDSAPI_URL "
                "and CDSAPI_KEY in .env / environment (see docs/ERA5_INGESTION.md). "
                "Credentials are never stored in config/settings.yaml."
            )
        try:
            import cdsapi
        except ImportError as exc:
            raise IngestionError(
                "cdsapi is required for ERA5 ingestion: pip install 'cdsapi>=0.7.2'"
            ) from exc

        kwargs: dict[str, str] = {}
        creds = getattr(self.settings, "credentials", {}) or {}
        url = os.environ.get("CDSAPI_URL") or os.environ.get("CDS_API_URL") or creds.get("CDSAPI_URL") or creds.get("CDS_API_URL")
        key = os.environ.get("CDSAPI_KEY") or os.environ.get("CDS_API_KEY") or creds.get("CDSAPI_KEY") or creds.get("CDS_API_KEY")
        if _valid_credential(url) and _valid_credential(key):
            kwargs["url"] = str(url)
            kwargs["key"] = str(key)
        return cdsapi.Client(**kwargs) if kwargs else cdsapi.Client()

    def configured_variables(self) -> list[str]:
        """Return configured CDS variables, verifying the required set is present."""
        variables = self.source_config.get("variables")
        if not isinstance(variables, list) or not all(isinstance(v, str) for v in variables):
            raise IngestionError("'sources.era5.variables' must be a list of CDS variable names")
        selected = list(dict.fromkeys(v.strip() for v in variables if v.strip()))
        missing = sorted(set(REQUIRED_ERA5_VARIABLES) - set(selected))
        if missing:
            raise IngestionError(
                "ERA5 configuration is missing required variables (no values will be "
                f"fabricated): {missing}"
            )
        return selected

    def expected_version(self, start_utc: str | datetime, end_utc: str | datetime) -> tuple[str, str]:
        """Return ``(version, version_source)`` from date age (see module docstring)."""
        start = _parse_utc(start_utc)
        end = _parse_utc(end_utc)
        today = self._now().date()
        final_lag = int(self.ingestion_cfg["final_lag_days"])
        preliminary_lag = int(self.ingestion_cfg["preliminary_lag_days"])
        if end.date() <= today - timedelta(days=final_lag):
            return "era5_final", "date_heuristic"
        if end.date() >= today - timedelta(days=preliminary_lag):
            return "era5t", "date_heuristic"
        return "era5t", "date_heuristic_inconclusive"

    # -- Request construction -----------------------------------------------

    def build_request(
        self,
        state: Mapping[str, Any],
        start_utc: str | datetime,
        end_utc: str | datetime,
        *,
        legacy_format: bool = False,
    ) -> dict[str, Any]:
        """Build an official CDS ``reanalysis-era5-single-levels`` request."""
        start = _parse_utc(start_utc)
        end = _parse_utc(end_utc)
        max_days = int(self.ingestion_cfg["max_window_days"])
        if start > end:
            raise IngestionError(f"start_utc ({start}) is after end_utc ({end})")
        for label, dt in (("start_utc", start), ("end_utc", end)):
            if (dt.minute, dt.second, dt.microsecond) != (0, 0, 0):
                raise IngestionError(f"{label} must be aligned to the top of an hour: {dt}")
        hours = int((end - start).total_seconds() // 3600) + 1
        if hours > max_days * 24:
            raise IngestionError(
                f"ERA5 window ({hours} hours) exceeds configured maximum of "
                f"{max_days} days; split the period into <= 7-day windows"
            )

        bbox = state.get("bbox")
        if not isinstance(bbox, Mapping):
            raise IngestionError(f"State {state.get('name')!r} has no bbox mapping")
        area_order = self.source_config.get("area_order") or list(CDS_AREA_ORDER)
        if tuple(area_order) != CDS_AREA_ORDER:
            raise IngestionError(f"Unsupported CDS area_order: {area_order!r}")
        try:
            area = [float(bbox[side]) for side in CDS_AREA_ORDER]
        except (KeyError, TypeError, ValueError) as exc:
            raise IngestionError(f"Invalid bbox for state {state.get('name')!r}: {exc}") from exc
        north, west, south, east = area
        if not (-90 <= south < north <= 90 and -180 <= west < east <= 180):
            raise IngestionError(f"Invalid bbox coordinates for state {state.get('name')!r}: {area}")
        for lat in (north, south):
            if lat > 90 or lat < -90:
                raise IngestionError("Latitude out of CDS range")
        for lon in (west, east):
            if lon > 180 or lon < -180:
                raise IngestionError("Longitude out of CDS range")

        # Hourly timestamps inclusive of start and end. CDS expects
        # year=YYYY, month=MM, day=DD, time=HH:MM lists.
        hours = int((end - start).total_seconds() // 3600) + 1
        times = [(start + timedelta(hours=h)).strftime("%H:%M") for h in range(hours)]
        calendar_days = sorted({(start + timedelta(hours=h)).strftime("%Y-%m-%d") for h in range(hours)})
        years = sorted({d[:4] for d in calendar_days})
        months = sorted({d[5:7] for d in calendar_days})
        days = sorted({d[8:10] for d in calendar_days})

        request: dict[str, Any] = {
            "product_type": self.source_config.get("product_type", "reanalysis"),
            "year": years,
            "month": months,
            "day": days,
            "time": times,
            "variable": self.configured_variables(),
            "area": area,
        }
        if legacy_format:
            request["format"] = str(self.source_config.get("format", "netcdf"))
        else:
            request["data_format"] = str(self.source_config.get("data_format", "netcdf"))
            download_format = self.source_config.get("download_format")
            if download_format:
                request["download_format"] = str(download_format)

        grid = self.source_config.get("grid")
        if grid:
            if not isinstance(grid, (list, tuple)) or len(grid) != 2:
                raise IngestionError("'sources.era5.grid' must be [lat_deg, lon_deg]")
            request["grid"] = [float(grid[0]), float(grid[1])]
        return request

    def _iter_windows(
        self,
        start: datetime,
        end: datetime,
    ) -> Iterable[tuple[datetime, datetime]]:
        if not self.ingestion_cfg["chunk_by_day"]:
            yield start, end
            return
        current = start
        while current <= end:
            day_end = min(
                current.replace(hour=23, minute=0, second=0, microsecond=0),
                end,
            )
            yield current, day_end
            current = day_end + timedelta(hours=1)

    # -- Bronze paths & idempotency -----------------------------------------

    def _target_paths(
        self,
        state: Mapping[str, Any],
        request: Mapping[str, Any],
        start: datetime,
        end: datetime,
        *,
        version: str | None = None,
    ) -> tuple[Path, Path, str]:
        """Return ``(netcdf_path, sidecar_path, fingerprint)`` for one request.

        ``version`` (`era5t` or `era5_final`) is part of both the folder name
        and the fingerprint, so an ERA5T file and a later final ERA5 revision
        of the same window coexist immutably in the Bronze layer.
        """
        version = version or self.expected_version(start, end)[0]
        fingerprint = _digest({
            "dataset": ERA5_DATASET,
            "version": version,
            "state_code": str(state.get("code", "")),
            "state_name": str(state.get("name", "")),
            "start_utc": start.isoformat(),
            "end_utc": end.isoformat(),
            "request": request,
        })
        date_part = (
            f"date={start.date().isoformat()}"
            if start.date() == end.date()
            else f"date={start.date().isoformat()}_to_{end.date().isoformat()}"
        )
        folder = (
            self.bronze_dir
            / date_part
            / f"bbox={_slug(str(state.get('code', state.get('name', 'unknown'))))}"
            / f"version={_slug(version)}"
        )
        stem = f"request={fingerprint[:16]}"
        return folder / f"{stem}.nc", folder / f"{stem}.meta.json", fingerprint

    def _archive_corrupt(self, path: Path, reason: str) -> None:
        """Preserve questionable original data rather than deleting it."""
        if not path.exists():
            return
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        archive = path.with_name(f"{path.name}.incomplete-{stamp}")
        shutil.move(str(path), str(archive))
        log.warning("Archived incomplete/corrupt Bronze file to %s (%s)", archive, reason)

    def validate_file(
        self,
        path: Path,
        *,
        expected_variables: Iterable[str] | None = None,
        check_variables: bool | None = None,
    ) -> dict[str, Any]:
        """Validate a Bronze NetCDF file without downloading anything.

        Returns a report with ``valid``, ``issues``, checksum, size, NetCDF
        variables and global attributes. When xarray/netCDF4 is unavailable,
        magic-byte + sidecar checks still run and ``variables_checked`` is False.
        """
        path = Path(path)
        report: dict[str, Any] = {
            "path": str(path),
            "exists": path.is_file(),
            "size_bytes": 0,
            "sha256": None,
            "magic_ok": False,
            "variables_checked": False,
            "variables": [],
            "missing_variables": [],
            "attrs": {},
            "issues": [],
        }
        if not path.is_file():
            report["issues"].append("File does not exist")
            report["valid"] = False
            return report

        size = path.stat().st_size
        report["size_bytes"] = size
        report["sha256"] = _sha256_file(path)
        if size == 0:
            report["issues"].append("File is empty (0 bytes)")
        with path.open("rb") as fh:
            magic = fh.read(8)
        report["magic_ok"] = any(magic.startswith(sig) for sig in _NETCDF_MAGIC)
        if not report["magic_ok"]:
            report["issues"].append("Not a NetCDF file (unexpected magic bytes)")

        sidecar = path.with_suffix(".meta.json")
        if sidecar.is_file():
            try:
                meta = json.loads(sidecar.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                report["issues"].append(f"Invalid sidecar metadata: {exc}")
            else:
                expected_sha = meta.get("file", {}).get("sha256")
                if expected_sha and expected_sha != report["sha256"]:
                    report["issues"].append("Checksum does not match sidecar metadata")
                expected_size = meta.get("file", {}).get("size_bytes")
                if expected_size and expected_size != size:
                    report["issues"].append("File size does not match sidecar metadata")

        do_vars = self.ingestion_cfg["validate_netcdf_variables"] if check_variables is None else check_variables
        if do_vars and report["magic_ok"]:
            ds = None
            try:
                ds = _open_netcdf(path)
                if ds is not None:
                    report["variables_checked"] = True
                    report["variables"] = sorted(str(v) for v in ds.data_vars)
                    report["attrs"] = {str(k): str(v) for k, v in ds.attrs.items()}
                    wanted = list(expected_variables or REQUIRED_ERA5_VARIABLES)
                    report["missing_variables"] = sorted(set(wanted) - set(report["variables"]))
                    if report["missing_variables"]:
                        report["issues"].append(
                            "Missing required ERA5 variables: " + ", ".join(report["missing_variables"])
                        )
                    if "time" in ds.coords and ds.sizes.get("time", 0) == 0:
                        report["issues"].append("NetCDF contains zero time steps")
            except Exception as exc:
                report["issues"].append(f"Could not open NetCDF: {exc}")
            finally:
                if ds is not None:
                    ds.close()

        report["valid"] = not report["issues"]
        return report

    # -- Download -----------------------------------------------------------

    def _download_once(
        self,
        client: Any,
        dataset: str,
        request: Mapping[str, Any],
        target: Path,
        sidecar: Path,
        fingerprint: str,
        state: Mapping[str, Any],
        start: datetime,
        end: datetime,
    ) -> tuple[Path, bool]:
        """Perform one CDS retrieve; return (path, downloaded_new)."""
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.is_file() and sidecar.is_file():
            try:
                meta = json.loads(sidecar.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                meta = {}
            report = self.validate_file(target)
            if (
                meta.get("request_fingerprint") == fingerprint
                and meta.get("file", {}).get("sha256") == report["sha256"]
                and report["valid"]
            ):
                log.info("Reusing verified Bronze file: %s", target)
                return target, False
            reason = "; ".join(report["issues"]) or "sidecar fingerprint or checksum mismatch"
            self._archive_corrupt(target, reason)
            sidecar.unlink(missing_ok=True)

        # A Bronze payload without provenance is not trusted; archive it before retrying.
        if target.is_file() and not sidecar.is_file():
            self._archive_corrupt(target, "missing provenance sidecar")
        part = target.with_name(target.name + ".part")
        if part.exists():
            self._archive_corrupt(part, "leftover partial download")

        log.info("Requesting ERA5 from CDS: state=%s window=%s..%s", state.get("code"), start.isoformat(), end.isoformat())
        cds_response = client.retrieve(dataset, dict(request), str(part))

        # Some client versions return the written path instead of populating target.
        if not part.is_file() and isinstance(cds_response, (str, Path)):
            returned = Path(cds_response)
            if returned.is_file() and returned != part:
                shutil.copyfile(returned, part)

        report = self.validate_file(part)
        if not report["valid"]:
            self._archive_corrupt(part, "; ".join(report["issues"]))
            raise IngestionError(
                f"CDS download for state {state.get('code')!r} failed validation: "
                + "; ".join(report["issues"])
            )

        os.replace(part, target)
        version, version_source = self._resolve_version(target, start, end, report)
        # NetCDF global attributes take precedence over the date heuristic; if
        # they disagree, place the file in its true version-scoped path so the
        # filename, sidecar and metadata always agree.
        expected_version = self.expected_version(start, end)[0]
        if version != expected_version:
            resolved_target, resolved_sidecar, resolved_fp = self._target_paths(
                state, request, start, end, version=version
            )
            if resolved_target != target:
                resolved_target.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(target), str(resolved_target))
                target, sidecar, fingerprint = resolved_target, resolved_sidecar, resolved_fp
                log.warning(
                    "CDS returned %s (from NetCDF attributes) for %s..%s; "
                    "stored at version-scoped path %s",
                    version, start.isoformat(), end.isoformat(), target,
                )
        request_id = None
        if isinstance(cds_response, Mapping):
            request_id = cds_response.get("request_id")
        elif cds_response is not None:
            reply = getattr(cds_response, "reply", None)
            if isinstance(reply, Mapping):
                request_id = reply.get("request_id")
            elif hasattr(cds_response, "get"):
                try:
                    request_id = cds_response.get("request_id")
                except Exception:  # pragma: no cover - defensive against client variations
                    request_id = None

        acquired = self._now().astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        try:
            from importlib.metadata import PackageNotFoundError, version as package_version
            try:
                client_version = package_version("cdsapi")
            except PackageNotFoundError:
                client_version = "unknown"
        except ImportError:  # pragma: no cover - Python < 3.8
            client_version = "unknown"

        meta = {
            "schema_version": 1,
            "request_fingerprint": fingerprint,
            "dataset": dataset,
            "product_type": request.get("product_type"),
            "source": "copernicus_cds",
            "source_url": CDS_API_URL,
            "cds_request_id": request_id,
            "cdsapi_client_version": client_version,
            "state": {
                "name": state.get("name"),
                "code": state.get("code"),
                "lgd_state_code": state.get("lgd_state_code"),
                "bbox": {side: float(state["bbox"][side]) for side in CDS_AREA_ORDER},
            },
            "window": {
                "start_utc": start.isoformat().replace("+00:00", "Z"),
                "end_utc": end.isoformat().replace("+00:00", "Z"),
                "hours": int((end - start).total_seconds() // 3600) + 1,
            },
            "request": dict(request),
            "variables": report["variables"] or list(request["variables"]),
            "version": version,
            "version_source": version_source,
            "acquisition_time_utc": acquired,
            "retrieved_at_utc": acquired,
            "file": {
                "name": target.name,
                "relative_path": str(target),
                "format": request.get("data_format") or request.get("format", "netcdf"),
                "size_bytes": report["size_bytes"],
                "sha256": report["sha256"],
                "checksum_algorithm": "sha256",
            },
        }
        _atomic_write_json(sidecar, meta)
        log.info("Stored ERA5 Bronze file: %s (%d bytes, %s)", target, report["size_bytes"], version)
        return target, True

    def _resolve_version(
        self,
        path: Path,
        start: datetime,
        end: datetime,
        report: Mapping[str, Any],
    ) -> tuple[str, str]:
        attrs = " ".join(str(v) for v in report.get("attrs", {}).values()).lower()
        if "era5t" in attrs or "preliminary" in attrs:
            return "era5t", "netcdf_global_attributes"
        if any(token in attrs for token in ("final era5", "era5 final", "era5_final", "final reanalysis")):
            return "era5_final", "netcdf_global_attributes"
        return self.expected_version(start, end)

    def _retrieve_with_retries(
        self,
        client: Any,
        request: Mapping[str, Any],
        target: Path,
        sidecar: Path,
        fingerprint: str,
        state: Mapping[str, Any],
        start: datetime,
        end: datetime,
    ) -> tuple[Path, bool]:
        max_retries = max(1, int(self.ingestion_cfg["max_retries"]))
        base = float(self.ingestion_cfg["backoff_seconds"])
        multiplier = float(self.ingestion_cfg["backoff_multiplier"])
        cap = float(self.ingestion_cfg["max_backoff_seconds"])

        last_exc: BaseException | None = None
        for attempt in range(1, max_retries + 1):
            try:
                return self._download_once(
                    client, ERA5_DATASET, request, target, sidecar,
                    fingerprint, state, start, end,
                )
            except IngestionError as exc:
                # Validation failures are deterministic: do not retry.
                if "failed validation" in str(exc):
                    raise
                last_exc = exc
                if attempt >= max_retries or not _is_retryable(exc):
                    raise IngestionError(
                        f"CDS ERA5 request failed for state {state.get('code')!r} "
                        f"(attempt {attempt}/{max_retries}): {exc}"
                    ) from exc
            except Exception as exc:
                last_exc = exc
                if attempt >= max_retries or not _is_retryable(exc):
                    raise IngestionError(
                        f"CDS ERA5 request failed for state {state.get('code')!r} "
                        f"(attempt {attempt}/{max_retries}): {exc}"
                    ) from exc
            delay = min(base * (multiplier ** (attempt - 1)), cap)
            delay *= 1.0 + random.random() * 0.2  # jitter
            log.warning(
                "ERA5 CDS attempt %d/%d failed (%s); retrying in %.1fs",
                attempt, max_retries, last_exc, delay,
            )
            self._sleep(delay)
        raise IngestionError(f"CDS ERA5 request failed: {last_exc}")

    def fetch(self, *, state: Mapping[str, Any], start_utc: str, end_utc: str) -> Path:
        """Fetch one state bbox and UTC window; return the Bronze NetCDF path.

        Raises:
            IngestionError: on credential, request, API, retry or validation failure.
        """
        start = _parse_utc(start_utc)
        end = _parse_utc(end_utc)
        request = self.build_request(state, start, end)
        target, sidecar, fingerprint = self._target_paths(state, request, start, end)
        client = self._get_client()

        try:
            path, _ = self._retrieve_with_retries(
                client, request, target, sidecar, fingerprint, state, start, end
            )
            return path
        except IngestionError as exc:
            # CDS migrated request keys (`format` -> `data_format` +
            # `download_format`). Fall back once to legacy keys on a 4xx
            # signalling an unsupported parameter.
            status = _http_status(exc)
            text = str(exc).lower()
            looks_like_format_error = any(
                token in text
                for token in ("data_format", "download_format", "unexpected", "unknown", "invalid parameter")
            )
            if status == 400 and looks_like_format_error and ("data_format" in request or "download_format" in request):
                legacy = self.build_request(state, start, end, legacy_format=True)
                legacy_target, legacy_sidecar, legacy_fp = self._target_paths(state, legacy, start, end)
                log.warning("Retrying ERA5 request with legacy CDS format keys")
                path, _ = self._retrieve_with_retries(
                    client, legacy, legacy_target, legacy_sidecar, legacy_fp, state, start, end
                )
                return path
            raise

    def ingest_all(
        self,
        states: Iterable[Mapping[str, Any]] | None = None,
        start_utc: str | datetime | None = None,
        end_utc: str | datetime | None = None,
    ) -> dict[str, Any]:
        """Ingest all configured states over the configured 7-day window."""
        settings = self.settings
        if states is None:
            if settings is None:
                raise IngestionError("No states provided and no Settings attached")
            states = settings.states
        if start_utc is None or end_utc is None:
            if settings is None:
                raise IngestionError("No time window provided and no Settings attached")
            start_utc = settings.start_utc
            end_utc = settings.end_utc

        start = _parse_utc(start_utc)
        end = _parse_utc(end_utc)
        files: list[Path] = []
        downloaded = 0
        skipped = 0
        entries: list[dict[str, Any]] = []
        for state in states:
            for win_start, win_end in self._iter_windows(start, end):
                request = self.build_request(state, win_start, win_end)
                target, sidecar, fingerprint = self._target_paths(state, request, win_start, win_end)
                client = self._get_client()
                try:
                    path, is_new = self._retrieve_with_retries(
                        client, request, target, sidecar, fingerprint, state, win_start, win_end
                    )
                except IngestionError as exc:
                    status = _http_status(exc)
                    text = str(exc).lower()
                    looks_like_format_error = any(
                        token in text
                        for token in ("data_format", "download_format", "unexpected", "unknown", "invalid parameter")
                    )
                    if status == 400 and looks_like_format_error and "format" in request:
                        legacy = self.build_request(state, win_start, win_end, legacy_format=True)
                        legacy_target, legacy_sidecar, legacy_fp = self._target_paths(state, legacy, win_start, win_end)
                        log.warning("Retrying ERA5 request with legacy CDS format keys")
                        path, is_new = self._retrieve_with_retries(
                            client, legacy, legacy_target, legacy_sidecar, legacy_fp,
                            state, win_start, win_end,
                        )
                    else:
                        raise
                files.append(path)
                downloaded += int(is_new)
                skipped += int(not is_new)
                meta = json.loads(path.with_suffix(".meta.json").read_text(encoding="utf-8"))
                entries.append({
                    "state_code": state.get("code"),
                    "state_name": state.get("name"),
                    "start_utc": meta["window"]["start_utc"],
                    "end_utc": meta["window"]["end_utc"],
                    "file": str(path),
                    "sidecar": str(path.with_suffix(".meta.json")),
                    "sha256": meta["file"]["sha256"],
                    "version": meta["version"],
                    "version_source": meta["version_source"],
                    "acquisition_time_utc": meta["acquisition_time_utc"],
                })

        manifest_path = self.bronze_dir / "era5_manifest.json"
        _atomic_write_json(manifest_path, {
            "dataset": ERA5_DATASET,
            "generated_at_utc": self._now().astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
            "window": {
                "start_utc": start.isoformat().replace("+00:00", "Z"),
                "end_utc": end.isoformat().replace("+00:00", "Z"),
            },
            "states": [s.get("code") for s in states],
            "downloaded": downloaded,
            "reused": skipped,
            "files": entries,
        })
        self.summary = {
            "files": files, "downloaded": downloaded, "skipped": skipped,
            "manifest": manifest_path, "entries": entries,
        }
        return self.summary


def main() -> int:
    """CLI entry point: ``python -m india_weather.ingestion.era5_ingestor``."""
    from india_weather.config import DEFAULT_CONFIG_PATH, load_settings
    from india_weather.utils.logging import get_logger, setup_logging

    settings = load_settings(DEFAULT_CONFIG_PATH)
    setup_logging(settings.logging, base_dir=settings.project_root)
    log = get_logger(__name__)
    if not settings.era5.get("enabled", True):
        log.info("ERA5 ingestion disabled in settings.yaml")
        return 0
    ingestor = ERA5Ingestor(settings.era5, settings.raw_dir, settings=settings)
    result = ingestor.ingest_all()
    log.info(
        "ERA5 ingestion complete: %d downloaded, %d reused, manifest=%s",
        result["downloaded"], result["skipped"], result["manifest"],
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
