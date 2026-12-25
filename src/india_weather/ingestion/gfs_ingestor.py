"""NOAA GFS 0.25-degree forecast ingestion into the Bronze layer.

Purpose:
    Acquire real NOAA Global Forecast System (GFS) GRIB2 forecasts for the
    configured Indian states, 00 UTC cycles (at least one run per day),
    beginning three days before the seven-day target window and continuing
    through its last day, with at least 72 hours (3 days) of forecast lead
    coverage for every collected run. Original GRIB2 messages are stored
    immutably with complete provenance metadata.

Official NOAA products (verified against real files):
    - AWS Open Data ``noaa-gfs-bdp-pds``:
      ``gfs.YYYYMMDD/HH/atmos/gfs.tHHz.pgrb2.0p25.fHHH`` plus ``.idx``.
      Works for historical dates (e.g. 2026-04-01). ``.idx`` provides exact
      GRIB message byte offsets so only required messages are fetched via
      HTTP Range requests, then spatially subset to the state bbox with ecCodes.
    - NOMADS GRIB filter:
      ``https://nomads.ncep.noaa.gov/cgi-bin/filter_gfs_0p25.pl``
      Server-side variable/level/subregion filtering for recent cycles
      (~10 days); returns original NOAA GRIB2 bytes already cropped to bbox.

Variable availability (verified on 2026-04-01 and 2026-12-25 GRIB2 messages):
    ``name`` below is the NOMADS / .idx ABI name; ``short_name`` is ecCodes.
    TMP(2t), DPT(2d), RH(2r), UGRD/VGRD(10u/10v at 10 m, u/v at 100 m),
    GUST(gust), APCP(tp), DSWRF(sdswrf), TCDC(tcc), PRMSL(prmsl).
    See ``docs/GFS_INGESTION.md`` for the full audit and unsupported variables.

Accumulation semantics:
    - ``APCP`` / ``tp``: kg m**-2 (== mm) accumulated over the ``stepRange``
      in the GRIB product definition template 8. NOAA publishes both a
      *period accumulation* (e.g. 0-1, 114-120, 120-123 hours) and a
      *cumulative-since-run-start* field (0-5 day, 0-10 day). This ingestor
      selects the period accumulation; hourly rate = accumulated mm /
      stepRange hours (or successive cumulative differences).
    - ``DSWRF`` / ``sdswrf``: downward short-wave radiation flux in W m**-2,
      pdt 8 with statistical processing "average" over ``stepRange``. It is
      already an averaged flux (GHI-relevant), NOT a J m**-2 cumulative sum;
      do not divide by 3600. For a period energy total multiply by hours.
    - ``f000`` has no APCP/DSWRF messages (analysis step); that is expected.

Reliability:
    - Atomic ``.part`` writes, SHA-256 checksums, idempotent skip of verified
      files, archiving of corrupt/partial files instead of deleting them.
    - Exponential backoff + jitter for network errors, 408, 429, and 5xx.
    - 404 (unavailable forecast file) is recorded without retrying; NOMADS
      "Request for Old Data" (403) automatically falls back to AWS S3.
    - Dedup identity is (source, model, initialization time, forecast lead
      time); older runs are never overwritten by newer ones.
"""

from __future__ import annotations

import hashlib
import json
import math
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

GFS_SOURCE = "GFS"
GFS_MODEL = "gfs_0p25"
GFS_GRIB_MAGIC = b"GRIB"
DEFAULT_AWS_S3_BASE = "https://noaa-gfs-bdp-pds.s3.amazonaws.com"

DEFAULT_INGESTION: dict[str, Any] = {
    "cycles_utc": [0],
    "pre_run_days": 3,
    "min_lead_hours": 72,
    "cover_target_plus_min_lead": True,
    "max_lead_hours": 240,
    "backend": "auto",
    "nomads_retention_days": 10,
    "crop_to_bbox": True,
    "max_retries": 4,
    "backoff_seconds": 3.0,
    "backoff_multiplier": 2.0,
    "max_backoff_seconds": 60.0,
    "timeout_seconds": 120,
    "validate_grib_messages": True,
}

DEFAULT_FORECAST_HOURS: dict[str, Any] = {
    "start": 0,
    "end": 120,
    "step": 1,
    "extended_end": 240,
    "extended_step": 3,
}

NOMADS_LEVEL_FLAGS: dict[str, str] = {
    "2 m above ground": "lev_2_m_above_ground",
    "10 m above ground": "lev_10_m_above_ground",
    "100 m above ground": "lev_100_m_above_ground",
    "surface": "lev_surface",
    "entire atmosphere": "lev_entire_atmosphere",
    "mean sea level": "lev_mean_sea_level",
}

_IDX_RE = re.compile(r"^\d+:(\d+):d=(\d{10}):([^:]+):([^:]+):([^:]*):")
_RANGE_RE = re.compile(r"^(\d+)-(\d+)\s+(hour|day)")
_SINGLE_RE = re.compile(r"^(\d+)\s+(hour|day)")
_RETRYABLE_HTTP = frozenset({408, 429, 500, 502, 503, 504})
_STATUS_RE = re.compile(r"\b([45]\d{2})\b")


class GFSUnavailableError(IngestionError):
    """Raised when NOAA has not published the requested forecast file (HTTP 404)."""


class GFSOldDataError(IngestionError):
    """Raised when NOMADS refuses historical data ('Request for Old Data')."""


# ---------------------------------------------------------------------------
# Helpers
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


def _iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name(path.name + ".part")
    with part.open("wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(part, path)


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _archive_incomplete(path: Path, *, now: datetime) -> Path | None:
    """Move a corrupt/partial Bronze artifact aside instead of deleting it."""
    if not path.exists():
        return None
    stamp = now.strftime("%Y%m%dT%H%M%S%fZ")
    target = path.with_name(f"{path.name}.incomplete-{stamp}")
    shutil.move(str(path), str(target))
    return target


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
                      "server error", "502", "503", "504")
    )


def _get_eccodes() -> Any:
    try:
        import eccodes
    except ImportError as exc:
        raise IngestionError(
            "GFS GRIB2 ingestion requires ecCodes: pip install 'eccodes>=1.7.0' "
            "(see requirements.txt)"
        ) from exc
    return eccodes


def _level_value(spec: Mapping[str, Any]) -> int:
    if spec.get("level_value") is not None:
        return int(spec["level_value"])
    level = str(spec.get("level", ""))
    match = re.search(r"(\d+)\s*m\b", level)
    return int(match.group(1)) if match else 0


def _canonical_short_name(short_name: Any, level: Any = 0) -> Any:
    """Normalise ecCodes level-specific aliases to the configured short names.

    Some ecCodes releases decode 100 m U/V wind as ``100u``/``100v`` and the
    time-averaged downward shortwave flux as ``avg_sdswrf``, whereas NOAA GFS
    GRIB2 uses ``u``/``v`` (heightAboveGround=100) and ``sdswrf``.
    """
    if short_name in ("100u", "100v") and int(level or 0) == 100:
        return str(short_name)[3:]
    if short_name == "avg_sdswrf":
        return "sdswrf"
    return short_name


def _grid_bbox_indices(
    bbox: Mapping[str, float],
    *,
    lat1: float,
    lat2: float,
    lon1: float,
    lon2: float,
    resolution: float,
    i_scans_negatively: int,
    j_scans_positively: int,
    ni: int,
    nj: int,
) -> tuple[int, int, int, int]:
    """Return inclusive (i0, i1, j0, j1) grid indices inside ``bbox``."""
    eps = 1e-6
    north, south = float(bbox["north"]), float(bbox["south"])
    west, east = float(bbox["west"]), float(bbox["east"])

    if j_scans_positively == 0:  # north -> south (GFS 0.25)
        j0 = math.ceil((lat1 - north) / resolution - eps)
        j1 = math.floor((lat1 - south) / resolution + eps)
    else:  # south -> north
        j0 = math.ceil((south - lat1) / resolution - eps)
        j1 = math.floor((north - lat1) / resolution + eps)
    if i_scans_negatively == 0:  # west -> east (GFS 0.25)
        i0 = math.ceil((west - lon1) / resolution - eps)
        i1 = math.floor((east - lon1) / resolution + eps)
    else:  # east -> west
        i0 = math.ceil((lon2 - east) / resolution - eps)
        i1 = math.floor((lon2 - west) / resolution + eps)

    j0, j1 = max(0, j0), min(nj - 1, j1)
    i0, i1 = max(0, i0), min(ni - 1, i1)
    if j1 < j0 or i1 < i0:
        raise IngestionError(f"bbox {bbox} does not intersect GRIB grid")
    return i0, i1, j0, j1


def _crop_grib_message(
    eccodes: Any,
    message: bytes,
    bbox: Mapping[str, float],
) -> tuple[bytes, dict[str, Any]]:
    """Spatially subset a regular lat/lon GRIB2 message to ``bbox``.

    Values are not altered beyond GRIB packing of the exact cropped grid
    slice; eccodes may re-pack with its own scaling, so the maximum absolute
    value difference is recorded in the returned info dict.
    """
    gid = eccodes.codes_new_from_message(message)
    try:
        ni = int(eccodes.codes_get(gid, "Ni"))
        nj = int(eccodes.codes_get(gid, "Nj"))
        if eccodes.codes_get(gid, "gridType") != "regular_ll":
            raise IngestionError("GFS crop requires a regular_ll grid")
        lat1 = float(eccodes.codes_get(gid, "latitudeOfFirstGridPointInDegrees"))
        lat2 = float(eccodes.codes_get(gid, "latitudeOfLastGridPointInDegrees"))
        lon1 = float(eccodes.codes_get(gid, "longitudeOfFirstGridPointInDegrees"))
        lon2 = float(eccodes.codes_get(gid, "longitudeOfLastGridPointInDegrees"))
        i_neg = int(eccodes.codes_get(gid, "iScansNegatively"))
        j_pos = int(eccodes.codes_get(gid, "jScansPositively"))
        res = abs(lat2 - lat1) / max(1, nj - 1)
        i0, i1, j0, j1 = _grid_bbox_indices(
            bbox, lat1=lat1, lat2=lat2, lon1=lon1, lon2=lon2,
            resolution=res, i_scans_negatively=i_neg,
            j_scans_positively=j_pos, ni=ni, nj=nj,
        )
        full_grid = (i0 == 0 and i1 == ni - 1 and j0 == 0 and j1 == nj - 1)
        original_grid = {
            "Ni": ni, "Nj": nj,
            "latitudeOfFirstGridPointInDegrees": lat1,
            "latitudeOfLastGridPointInDegrees": lat2,
            "longitudeOfFirstGridPointInDegrees": lon1,
            "longitudeOfLastGridPointInDegrees": lon2,
        }
        if full_grid:
            return message, {"cropped": False, "original_grid": original_grid,
                             "crop_bbox": bbox, "max_value_delta": 0.0}

        import numpy as np

        values = np.asarray(eccodes.codes_get_values(gid), dtype="float64").reshape(nj, ni)
        sub = values[j0:j1 + 1, i0:i1 + 1]
        new_lat1 = lat1 - j0 * res if j_pos == 0 else lat1 + j0 * res
        new_lat2 = lat1 - j1 * res if j_pos == 0 else lat1 + j1 * res
        new_lon1 = lon1 + i0 * res if i_neg == 0 else lon1 - i0 * res
        new_lon2 = lon1 + i1 * res if i_neg == 0 else lon1 - i1 * res

        eccodes.codes_set(gid, "latitudeOfFirstGridPointInDegrees", new_lat1)
        eccodes.codes_set(gid, "latitudeOfLastGridPointInDegrees", new_lat2)
        eccodes.codes_set(gid, "longitudeOfFirstGridPointInDegrees", new_lon1)
        eccodes.codes_set(gid, "longitudeOfLastGridPointInDegrees", new_lon2)
        eccodes.codes_set(gid, "Ni", int(sub.shape[1]))
        eccodes.codes_set(gid, "Nj", int(sub.shape[0]))
        eccodes.codes_set(gid, "numberOfPoints", int(sub.size))
        try:
            eccodes.codes_set(gid, "bitsPerValue", int(eccodes.codes_get(gid, "bitsPerValue")))
        except Exception:  # encoding-specific key may be read-only
            pass
        eccodes.codes_set_values(gid, sub.flatten())
        cropped = eccodes.codes_get_message(gid)
    finally:
        eccodes.codes_release(gid)

    gid2 = eccodes.codes_new_from_message(cropped)
    try:
        decoded = np.asarray(eccodes.codes_get_values(gid2), dtype="float64").reshape(sub.shape)
        delta = float(np.nanmax(np.abs(decoded - sub))) if sub.size else 0.0
    finally:
        eccodes.codes_release(gid2)

    return cropped, {
        "cropped": True,
        "original_grid": original_grid,
        "crop_bbox": {
            "north": new_lat1 if j_pos == 0 else new_lat2,
            "south": new_lat2 if j_pos == 0 else new_lat1,
            "west": new_lon1 if i_neg == 0 else new_lon2,
            "east": new_lon2 if i_neg == 0 else new_lon1,
        },
        "crop_indices": {"i0": i0, "i1": i1, "j0": j0, "j1": j1},
        "max_value_delta": delta,
    }


def _split_grib_messages(data: bytes) -> list[bytes]:
    """Split a concatenated GRIB2 payload into individual original messages."""
    if not data.startswith(GFS_GRIB_MAGIC):
        raise IngestionError("Downloaded payload is not a GRIB2 message (bad magic)")
    messages: list[bytes] = []
    offset = 0
    while offset < len(data):
        if data[offset:offset + 4] != GFS_GRIB_MAGIC or offset + 16 > len(data):
            raise IngestionError(f"Malformed GRIB2 message header at byte {offset}")
        length = int.from_bytes(data[offset + 8:offset + 16], "big")
        if length < 16 or offset + length > len(data):
            raise IngestionError(
                f"Incomplete GRIB2 message at byte {offset}: declared {length} bytes"
            )
        messages.append(data[offset:offset + length])
        offset += length
    if not messages:
        raise IngestionError("Downloaded GRIB2 contains no messages")
    return messages


def _describe_grib_messages(
    eccodes: Any,
    data: bytes,
    *,
    expected_variables: Iterable[Mapping[str, Any]],
    lead_hours: int,
) -> list[dict[str, Any]]:
    """Validate GRIB2 bytes and return descriptors for every message."""
    descriptors: list[dict[str, Any]] = []
    for raw_message in _split_grib_messages(data):
        gid = eccodes.codes_new_from_message(raw_message)
        try:
            def get(key: str, default: Any = None) -> Any:
                try:
                    return eccodes.codes_get(gid, key)
                except Exception:
                    return default

            level_val = get("level")
            desc = {
                "short_name": _canonical_short_name(get("shortName"), level_val),
                "grib_short_name": get("shortName"),
                "name": get("name"),
                "param_id": get("paramId"),
                "type_of_level": get("typeOfLevel"),
                "level": get("level"),
                "step": get("step"),
                "step_range": get("stepRange"),
                "step_type": get("stepType"),
                "product_definition_template": get("productDefinitionTemplateNumber"),
                "statistical_processing": get("typeOfStatisticalProcessing"),
                "units": get("units"),
                "forecast_time": get("forecastTime"),
                "Ni": get("Ni"),
                "Nj": get("Nj"),
                "number_of_points": get("numberOfPoints"),
                "total_length": get("totalLength"),
                "data_date": get("dataDate"),
                "data_time": get("dataTime"),
            }
            values = eccodes.codes_get_values(gid)
            if len(values) == 0 or not all(math.isfinite(float(v)) for v in values):
                raise IngestionError("GRIB2 message has empty or non-finite values")
            desc["min_value"] = float(min(values))
            desc["max_value"] = float(max(values))
            descriptors.append(desc)
        finally:
            eccodes.codes_release(gid)

    if not descriptors:
        raise IngestionError("Downloaded GRIB2 contains no readable messages")

    # f000 is an analysis step: NOAA does not publish APCP/DSWRF accumulations.
    accum_names = {"tp", "sdswrf"}
    expected_required = [
        spec for spec in expected_variables
        if not (lead_hours == 0 and spec.get("short_name") in accum_names)
    ]
    present = {
        (d["short_name"], int(d["level"]) if isinstance(d["level"], (int, float)) else 0)
        for d in descriptors
    }
    missing = [
        f"{spec['name']}({spec['short_name']}@{_level_value(spec)})"
        for spec in expected_required
        if (spec.get("short_name"), _level_value(spec)) not in present
    ]
    if missing:
        raise IngestionError(
            f"GRIB2 for f{lead_hours:03d} is missing required variables: {', '.join(missing)}"
        )
    return descriptors


# ---------------------------------------------------------------------------
# Ingestor
# ---------------------------------------------------------------------------


class GFSIngestor:
    """Downloads GFS 0.25-degree GRIB2 forecasts into the immutable Bronze layer.

    ``fetch_run`` downloads one initialization cycle for one state and returns
    the path to that run's Bronze directory. ``ingest_all`` plans and executes
    all configured runs (start - 3 days through target end at 00 UTC), states,
    and lead times, and writes an append-only manifest.

    Args:
        source_config: ``sources.gfs`` mapping from ``config/settings.yaml``.
        raw_dir: root of the raw layer (usually ``storage.raw_dir``).
        session: optional requests-compatible HTTP session (injectable for tests).
        sleep_fn: injectable sleep function for retry backoff.
        now_fn: injectable UTC clock.
    """

    def __init__(
        self,
        source_config: Mapping[str, Any],
        raw_dir: str | Path,
        *,
        session: Any | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self.source_config = dict(source_config)
        self.raw_dir = Path(raw_dir) / "gfs"
        self.ingestion_cfg: dict[str, Any] = {
            **DEFAULT_INGESTION,
            **{
                k: v for k, v in (self.source_config.get("ingestion") or {}).items()
                if v is not None
            },
        }
        self.forecast_hours: dict[str, Any] = {
            **DEFAULT_FORECAST_HOURS,
            **{
                k: v for k, v in (self.source_config.get("forecast_hours") or {}).items()
                if v is not None
            },
        }
        self.variables: list[dict[str, Any]] = [
            dict(v) for v in (self.source_config.get("variables") or [])
        ]
        if not self.variables:
            raise IngestionError("sources.gfs.variables is empty")
        self.endpoints: dict[str, str] = {
            "nomads_filter": "https://nomads.ncep.noaa.gov/cgi-bin/filter_gfs_0p25.pl",
            "aws_s3_base": DEFAULT_AWS_S3_BASE,
            **(self.source_config.get("endpoints") or {}),
        }
        self.model = str(self.source_config.get("product") or GFS_MODEL)
        self.resolution = float(self.source_config.get("grid_resolution_deg") or 0.25)
        self._session = session
        self.sleep_fn = sleep_fn
        self.now_fn = now_fn or (lambda: datetime.now(timezone.utc))
        self.manifest_path = self.raw_dir / "gfs_manifest.json"

    # -- HTTP ----------------------------------------------------------------

    @property
    def session(self) -> Any:
        if self._session is None:
            import requests
            self._session = requests.Session()
        return self._session

    def _request_with_retries(
        self,
        url: str,
        *,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
        timeout: float | None = None,
    ) -> Any:
        """Issue a GET with exponential backoff; return response or None on 404."""
        max_retries = max(0, int(self.ingestion_cfg["max_retries"]))
        base_backoff = float(self.ingestion_cfg["backoff_seconds"])
        multiplier = float(self.ingestion_cfg["backoff_multiplier"])
        max_backoff = float(self.ingestion_cfg["max_backoff_seconds"])
        timeout = timeout or float(self.ingestion_cfg["timeout_seconds"])

        for attempt in range(max_retries + 1):
            try:
                resp = self.session.get(
                    url,
                    params=dict(params) if params else None,
                    headers=dict(headers) if headers else None,
                    timeout=timeout,
                )
                status = int(getattr(resp, "status_code", 200))
                if status == 404:
                    return None
                if status == 403 and "request for old data" in str(getattr(resp, "text", "")).lower():
                    raise GFSOldDataError(f"NOMADS does not serve historical data: {url}")
                if status in _RETRYABLE_HTTP or status >= 500:
                    raise IngestionError(f"HTTP {status} from {url}")
                if status >= 400:
                    raise IngestionError(
                        f"Non-retryable HTTP {status} from {url}: "
                        f"{str(getattr(resp, 'text', ''))[:200]}"
                    )
                return resp
            except (GFSOldDataError, IngestionError) as exc:
                if isinstance(exc, GFSOldDataError) or not _is_retryable(exc):
                    raise
                if attempt >= max_retries:
                    raise IngestionError(
                        f"Failed GET {url} after {max_retries + 1} attempts: {exc}"
                    ) from exc
                delay = min(base_backoff * (multiplier ** attempt), max_backoff)
                delay += random.uniform(0.0, min(1.0, delay * 0.25))
                log.warning("Retrying %s in %.1fs (attempt %d): %s", url, delay, attempt + 1, exc)
                self.sleep_fn(delay)
            except Exception as exc:
                if attempt >= max_retries or not _is_retryable(exc):
                    raise IngestionError(f"Failed GET {url}: {exc}") from exc
                delay = min(base_backoff * (multiplier ** attempt), max_backoff)
                delay += random.uniform(0.0, min(1.0, delay * 0.25))
                log.warning("Retrying %s in %.1fs (attempt %d): %s", url, delay, attempt + 1, exc)
                self.sleep_fn(delay)
        raise IngestionError(f"Failed GET {url}")

    # -- Planning / identity -------------------------------------------------

    def plan_runs(
        self,
        start_utc: str | datetime,
        end_utc: str | datetime,
        *,
        cycles_utc: Iterable[int] | None = None,
        pre_run_days: int | None = None,
    ) -> list[datetime]:
        """00 UTC (or configured cycles) from start - pre_run_days through end."""
        start = _parse_utc(start_utc)
        end = _parse_utc(end_utc)
        if start > end:
            raise IngestionError("start_utc must not be after end_utc")
        cycles = sorted(set(int(c) for c in (
            cycles_utc if cycles_utc is not None else self.ingestion_cfg["cycles_utc"]
        )))
        if not cycles or any(c < 0 or c > 23 for c in cycles):
            raise IngestionError("cycles_utc must contain hours 0..23")
        lead_days = int(pre_run_days if pre_run_days is not None else self.ingestion_cfg["pre_run_days"])
        if lead_days < 0:
            raise IngestionError("pre_run_days must be non-negative")

        first_date = (start - timedelta(days=lead_days)).date()
        last_date = end.date()
        runs: list[datetime] = []
        day = first_date
        while day <= last_date:
            for hour in cycles:
                run = datetime(day.year, day.month, day.day, hour, tzinfo=timezone.utc)
                if run <= end:
                    runs.append(run)
            day += timedelta(days=1)
        return runs

    def plan_lead_hours(
        self,
        run_time_utc: str | datetime,
        target_end_utc: str | datetime | None = None,
        *,
        min_lead_hours: int | None = None,
        max_lead_hours: int | None = None,
    ) -> list[int]:
        """Lead hours for one run: hourly through f120, 3-hourly beyond.

        Guarantees at least ``min_lead_hours`` (default 72) of coverage and,
        when ``target_end_utc`` is supplied and
        ``cover_target_plus_min_lead`` is true, extends through the target
        window plus ``min_lead_hours`` (capped at ``max_lead_hours`` / 240).
        """
        run = _parse_utc(run_time_utc)
        min_lead = int(min_lead_hours if min_lead_hours is not None
                       else self.ingestion_cfg["min_lead_hours"])
        cap = int(max_lead_hours if max_lead_hours is not None
                  else self.ingestion_cfg["max_lead_hours"])
        if min_lead < 0 or cap < 0:
            raise IngestionError("Invalid min_lead_hours / max_lead_hours")
        explicit_cap = max_lead_hours is not None

        needed = min_lead
        if target_end_utc is not None and self.ingestion_cfg.get("cover_target_plus_min_lead", True):
            hours_to_end = max(0, math.ceil((_parse_utc(target_end_utc) - run).total_seconds() / 3600))
            needed = max(needed, hours_to_end + min_lead)
        max_lead = min(cap, needed)

        hourly_end = int(self.forecast_hours["end"])
        hourly_step = max(1, int(self.forecast_hours["step"]))
        ext_end = int(self.forecast_hours.get("extended_end", hourly_end))
        ext_step = max(1, int(self.forecast_hours.get("extended_step", 3)))

        leads = list(range(int(self.forecast_hours["start"]), min(hourly_end, max_lead) + 1, hourly_step))
        if max_lead > hourly_end and ext_end > hourly_end:
            first_ext = ((hourly_end + ext_step) // ext_step) * ext_step
            leads.extend(range(first_ext, min(ext_end, max_lead) + 1, ext_step))
        if not leads:
            raise IngestionError("No forecast lead hours matched configuration")
        if not explicit_cap and max(leads) < min_lead:
            raise IngestionError(
                f"Configured forecast steps cannot cover min_lead_hours={min_lead}"
            )
        return sorted(set(leads))

    def dedup_key(self, run_time_utc: str | datetime, lead_hours: int) -> str:
        """Duplicate identity: (source, model, initialization time, lead time)."""
        return _digest({
            "source": GFS_SOURCE,
            "model": self.model,
            "init_time_utc": _iso_utc(_parse_utc(run_time_utc)),
            "lead_hours": int(lead_hours),
        })

    def bronze_path(
        self,
        run_time_utc: str | datetime,
        lead_hours: int,
        state: Mapping[str, Any],
    ) -> Path:
        run = _parse_utc(run_time_utc)
        tag = run.strftime("%Y%m%d%H")
        code = str(state.get("code") or state.get("name") or "unknown")
        return (
            self.raw_dir
            / f"run={tag}"
            / f"f{int(lead_hours):03d}"
            / f"state={code}"
            / f"{self.model}_{tag}_f{int(lead_hours):03d}_{code}.grib2"
        )

    def _choose_backend(self, run_time_utc: datetime) -> str:
        configured = str(self.ingestion_cfg.get("backend", "auto")).lower()
        if configured in ("nomads", "aws_s3"):
            return configured
        if configured != "auto":
            raise IngestionError(f"Unknown GFS backend: {configured!r}")
        age_days = (self.now_fn().astimezone(timezone.utc) - run_time_utc).total_seconds() / 86400.0
        retention = float(self.ingestion_cfg.get("nomads_retention_days", 10))
        return "nomads" if -0.5 <= age_days <= retention else "aws_s3"

    # -- Backends ------------------------------------------------------------

    def _nomads_params(
        self,
        run_time_utc: datetime,
        lead_hours: int,
        state: Mapping[str, Any],
    ) -> dict[str, str]:
        tag = run_time_utc.strftime("%Y%m%d%H")
        params: dict[str, str] = {
            "file": f"gfs.t{run_time_utc:%H}z.pgrb2.0p25.f{lead_hours:03d}",
            "dir": f"/gfs.{tag[:8]}/{run_time_utc:%H}/atmos",
            "subregion": "",
        }
        bbox = state["bbox"]
        # Snap subregion outward to the 0.25 deg GFS grid so edge cells are kept.
        params["leftlon"] = f"{math.floor(float(bbox['west']) / self.resolution) * self.resolution:g}"
        params["rightlon"] = f"{math.ceil(float(bbox['east']) / self.resolution) * self.resolution:g}"
        params["toplat"] = f"{math.ceil(float(bbox['north']) / self.resolution) * self.resolution:g}"
        params["bottomlat"] = f"{math.floor(float(bbox['south']) / self.resolution) * self.resolution:g}"
        for var in self.variables:
            params[f"var_{var['name']}"] = "on"
            flag = NOMADS_LEVEL_FLAGS.get(str(var.get("level", "")))
            if flag:
                params[flag] = "on"
        return params

    def _filter_nomads_messages(self, data: bytes) -> bytes:
        """Keep one preferred original GRIB2 message per configured variable.

        NOMADS emits two APCP and two TCDC messages (period vs cumulative /
        instantaneous vs period average). Select the same statistic used by
        the AWS .idx backend without altering any GRIB2 payload bytes.
        """
        ec = _get_eccodes()
        specs = {(s.get("short_name"), _level_value(s)): s for s in self.variables}
        groups: dict[tuple[Any, int], list[tuple[int, bytes]]] = {}
        for raw in _split_grib_messages(data):
            gid = ec.codes_new_from_message(raw)
            try:
                def get(key: str, default: Any = None) -> Any:
                    try:
                        return ec.codes_get(gid, key)
                    except Exception:
                        return default
                key = (_canonical_short_name(get("shortName"), get("level")), int(get("level", 0)))
                if key not in specs:
                    continue
                statistic = str(specs[key].get("statistic", "instant"))
                step_type = str(get("stepType") or "")
                step_range = str(get("stepRange") or "")
                m = _RANGE_RE.match(step_range)
                start_h = int(m.group(1)) * (24 if m.group(3) == "day" else 1) if m else 0
                duration_h = (int(m.group(2)) - int(m.group(1))) * (
                    24 if m.group(3) == "day" else 1
                ) if m else 0
                if statistic == "instant":
                    score = 1000 if step_type == "instant" else 0
                elif statistic == "period_accum":
                    score = (1000 + start_h * 10 - duration_h) if step_type == "accum" else 0
                elif statistic == "period_avg":
                    score = (1000 + start_h * 10 - duration_h) if step_type == "avg" else 0
                else:
                    score = 0
                groups.setdefault(key, []).append((score, raw))
            finally:
                ec.codes_release(gid)
        if not groups:
            raise IngestionError("NOMADS GRIB2 contains none of the configured variables")
        return b"".join(max(group)[1] for group in groups.values())

    def _fetch_nomads(
        self,
        run_time_utc: datetime,
        lead_hours: int,
        state: Mapping[str, Any],
    ) -> tuple[bytes, dict[str, Any]]:
        url = self.endpoints["nomads_filter"]
        params = self._nomads_params(run_time_utc, lead_hours, state)
        resp = self._request_with_retries(url, params=params)
        if resp is None:
            raise GFSUnavailableError(f"NOMADS returned 404 for f{lead_hours:03d}")
        data = bytes(resp.content)
        filtered = False
        if self.ingestion_cfg.get("validate_grib_messages", True):
            filtered_data = self._filter_nomads_messages(data)
            filtered = len(filtered_data) != len(data)
            data = filtered_data
        final_url = str(getattr(resp, "url", url))
        return data, {
            "backend": "nomads",
            "file_url": final_url,
            "request_params": params,
            "cropped": True,
            "crop_method": "nomads_server_side_subregion",
            "crop_bbox": state["bbox"],
            "filtered_duplicate_messages": filtered,
            "max_value_delta": 0.0,
        }

    def _aws_file_url(self, run_time_utc: datetime, lead_hours: int) -> str:
        tag = run_time_utc.strftime("%Y%m%d%H")
        base = self.endpoints["aws_s3_base"].rstrip("/")
        return (
            f"{base}/gfs.{tag[:8]}/{run_time_utc:%H}/atmos/"
            f"gfs.t{run_time_utc:%H}z.pgrb2.0p25.f{lead_hours:03d}"
        )

    @staticmethod
    def _parse_idx(text: str) -> list[dict[str, Any]]:
        entries: list[dict[str, Any]] = []
        for line in text.splitlines():
            match = _IDX_RE.match(line.strip())
            if not match:
                continue
            offset, data_date, abi, level, stat = match.groups()
            entries.append({
                "offset": int(offset),
                "data_date": data_date,
                "abi": abi,
                "level": level,
                "stat": stat.strip(),
            })
        entries.sort(key=lambda e: e["offset"])
        return entries

    @staticmethod
    def _period_priority(stat: str) -> tuple[int, int, int]:
        """Rank period statistics: prefer hourly periods over multi-day totals."""
        start, duration = GFSIngestor._period_hours(stat)
        unit_days = 1 if "day" in stat else 0
        return (unit_days, -start, duration)

    @staticmethod
    def _period_hours(stat: str) -> tuple[int, int]:
        """Return (start_hour, duration_hours) from an idx statistics field."""
        m = _RANGE_RE.match(stat)
        if m:
            start, end, unit = int(m.group(1)), int(m.group(2)), m.group(3)
            factor = 24 if unit == "day" else 1
            return start * factor, (end - start) * factor
        m = _SINGLE_RE.match(stat)
        if m:
            val, unit = int(m.group(1)), m.group(2)
            hours = val * (24 if unit == "day" else 1)
            return 0, hours
        return 0, 0

    def _select_idx_entries(
        self,
        entries: list[dict[str, Any]],
        lead_hours: int,
    ) -> list[dict[str, Any]]:
        """Choose exactly one GRIB message per configured variable/level."""
        chosen: list[dict[str, Any]] = []
        for spec in self.variables:
            matches = [
                e for e in entries
                if e["abi"] == spec["name"] and e["level"] == spec["level"]
            ]
            statistic = str(spec.get("statistic", "instant"))
            if statistic == "instant":
                matches = [e for e in matches if "acc" not in e["stat"] and "ave" not in e["stat"]]
            elif statistic == "period_accum":
                matches = [e for e in matches if "acc" in e["stat"]]
                # Prefer hourly period accumulation over the since-run-start day total.
                matches.sort(key=lambda e: self._period_priority(e["stat"]))
            elif statistic == "period_avg":
                matches = [e for e in matches if "ave" in e["stat"]]
                matches.sort(key=lambda e: self._period_priority(e["stat"]))
            else:
                raise IngestionError(f"Unknown variable statistic {statistic!r}")

            if matches:
                chosen.append({**matches[0], "abi": spec["name"], "level": spec["level"],
                               "short_name": spec.get("short_name"), "statistic": statistic})
            elif lead_hours != 0 or spec.get("short_name") not in {"tp", "sdswrf"}:
                raise IngestionError(
                    f"GFS .idx has no {statistic} message for {spec['name']} "
                    f"at {spec['level']} (f{lead_hours:03d})"
                )
        return chosen

    def _read_range(self, url: str, start: int, end: int) -> bytes:
        expected = end - start + 1
        if expected <= 0 or expected > 32 * 1024 * 1024:
            raise IngestionError(f"Unreasonable GRIB message byte range {start}-{end}")
        resp = self._request_with_retries(
            url, headers={"Range": f"bytes={start}-{end}", "Accept-Encoding": "identity"}
        )
        if resp is None:
            raise GFSUnavailableError(f"HTTP 404 for byte range {start}-{end} of {url}")
        status = int(getattr(resp, "status_code", 200))
        content_range = str(getattr(resp, "headers", {}).get("Content-Range", ""))
        if status != 206 or not content_range:
            raise IngestionError(
                f"Server did not honor HTTP Range request for {url} "
                f"(status {status}, Content-Range={content_range!r})"
            )
        data = bytes(resp.content)
        if len(data) != expected:
            raise IngestionError(
                f"Incomplete GFS download: expected {expected} bytes, got {len(data)} "
                f"for {url} bytes={start}-{end}"
            )
        return data

    def _fetch_aws_s3(
        self,
        run_time_utc: datetime,
        lead_hours: int,
        state: Mapping[str, Any],
    ) -> tuple[bytes, dict[str, Any]]:
        file_url = self._aws_file_url(run_time_utc, lead_hours)
        idx_resp = self._request_with_retries(file_url + ".idx")
        if idx_resp is None:
            raise GFSUnavailableError(f"GFS .idx not available for f{lead_hours:03d}")
        entries = self._parse_idx(str(idx_resp.text))
        if not entries:
            raise IngestionError(f"Empty GFS .idx at {file_url}.idx")
        selected = self._select_idx_entries(entries, lead_hours)
        if not selected:
            raise GFSUnavailableError(
                f"No required variables available for f{lead_hours:03d}"
            )

        offsets = [e["offset"] for e in entries]
        messages: list[bytes] = []
        byte_ranges: list[dict[str, Any]] = []
        crop_info: dict[str, Any] | None = None
        for entry in selected:
            start = entry["offset"]
            try:
                next_pos = min(o for o in offsets if o > start)
                end = next_pos - 1
            except ValueError:
                # The final GRIB2 message in the file: read its own 16-byte
                # header to learn the exact message length (no HEAD needed).
                header = self._read_range(file_url, start, start + 15)
                msg_length = int.from_bytes(header[8:16], "big")
                if msg_length < 16:
                    raise IngestionError(f"Invalid GRIB2 length at byte {start} of {file_url}")
                end = start + msg_length - 1
            raw_msg = self._read_range(file_url, start, end)
            if not raw_msg.startswith(GFS_GRIB_MAGIC):
                raise IngestionError(f"Invalid GRIB2 message at bytes {start}-{end} of {file_url}")
            byte_ranges.append({
                "abi": entry["abi"], "level": entry["level"], "stat": entry["stat"],
                "start": start, "end": end, "sha256": _sha256_bytes(raw_msg),
            })
            if self.ingestion_cfg.get("crop_to_bbox", True):
                ec = _get_eccodes()
                raw_msg, info = _crop_grib_message(ec, raw_msg, state["bbox"])
                crop_info = info
            messages.append(raw_msg)

        return b"".join(messages), {
            "backend": "aws_s3",
            "file_url": file_url,
            "idx_url": file_url + ".idx",
            "cropped": bool(self.ingestion_cfg.get("crop_to_bbox", True)),
            "source_byte_ranges": byte_ranges,
            **(crop_info or {}),
        }

    def _fetch_resource(
        self,
        run_time_utc: datetime,
        lead_hours: int,
        state: Mapping[str, Any],
    ) -> tuple[bytes, dict[str, Any]]:
        backend = self._choose_backend(run_time_utc)
        if backend == "nomads":
            try:
                return self._fetch_nomads(run_time_utc, lead_hours, state)
            except (GFSOldDataError, GFSUnavailableError) as exc:
                if isinstance(exc, GFSOldDataError) or self.ingestion_cfg.get("backend") == "nomads":
                    if isinstance(exc, GFSOldDataError):
                        log.info("NOMADS old-data response; falling back to AWS S3")
                    else:
                        raise
                else:
                    log.info("NOMADS 404 for %s; trying AWS S3", _iso_utc(run_time_utc))
        return self._fetch_aws_s3(run_time_utc, lead_hours, state)

    # -- Bronze writing ------------------------------------------------------

    def _sidecar_path(self, path: Path) -> Path:
        return path.with_name(path.name + ".meta.json")

    def _existing_valid(self, path: Path, dedup_key: str) -> bool:
        sidecar = self._sidecar_path(path)
        if not path.is_file() or not sidecar.is_file():
            return False
        try:
            meta = json.loads(sidecar.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        if meta.get("dedup_key") != dedup_key:
            return False
        try:
            return meta.get("sha256") == _sha256_file(path) and path.stat().st_size == meta.get("size_bytes")
        except OSError:
            return False

    def _write_bronze(
        self,
        path: Path,
        data: bytes,
        meta: dict[str, Any],
        *,
        dedup_key: str,
        ec: Any,
    ) -> tuple[bool, Path | None]:
        """Return (downloaded_new, archived_incomplete_path); skip valid dupes."""
        now = self.now_fn().astimezone(timezone.utc)
        if self._existing_valid(path, dedup_key):
            return False, None

        if self.ingestion_cfg.get("validate_grib_messages", True):
            descriptors = _describe_grib_messages(
                ec, data, expected_variables=self.variables,
                lead_hours=int(meta["forecast_lead_hours"]),
            )
        else:
            descriptors = []

        archived = _archive_incomplete(path, now=now)
        sidecar = self._sidecar_path(path)
        if sidecar.exists():
            _archive_incomplete(sidecar, now=now)

        meta = {
            **meta,
            "dedup_key": dedup_key,
            "size_bytes": len(data),
            "sha256": _sha256_bytes(data),
            "ingestion_timestamp_utc": _iso_utc(now),
            "grib_messages": descriptors,
        }
        _atomic_write_bytes(path, data)
        _atomic_write_json(sidecar, meta)
        return True, archived

    def _update_manifest(
        self,
        entries: list[dict[str, Any]],
        *,
        unavailable: list[dict[str, Any]] | None = None,
        errors: list[dict[str, Any]] | None = None,
    ) -> None:
        existing: dict[str, Any] = {}
        if self.manifest_path.is_file():
            try:
                loaded = json.loads(self.manifest_path.read_text(encoding="utf-8"))
                if isinstance(loaded.get("entries"), dict):
                    existing = loaded["entries"]
            except (OSError, ValueError):
                log.warning("Ignoring unreadable GFS manifest at %s", self.manifest_path)
        for entry in entries:
            existing[entry["bronze_relative_path"]] = entry
        payload = {
            "schema_version": 1,
            "source": GFS_SOURCE,
            "model": self.model,
            "updated_at_utc": _iso_utc(self.now_fn().astimezone(timezone.utc)),
            "entries": existing,
            "unavailable": unavailable or [],
            "errors": errors or [],
        }
        _atomic_write_json(self.manifest_path, payload)

    # -- Public API ----------------------------------------------------------

    def fetch_run(
        self,
        *,
        run_time_utc: str,
        state: Mapping[str, Any],
        lead_hours: Iterable[int] | None = None,
        target_end_utc: str | datetime | None = None,
    ) -> Path:
        """Fetch all required forecast lead times for one run and one state.

        Returns:
            Path to the immutable run directory ``data/raw/gfs/run=YYYYMMDDHH``.
        """
        run = _parse_utc(run_time_utc)
        leads = (list(int(h) for h in lead_hours) if lead_hours is not None
                 else self.plan_lead_hours(run, target_end_utc))
        ec = _get_eccodes() if self.ingestion_cfg.get("validate_grib_messages", True) else None
        run_dir = self.raw_dir / f"run={run:%Y%m%d%H}"
        entries: list[dict[str, Any]] = []
        failures: list[str] = []

        for lead in leads:
            path = self.bronze_path(run, lead, state)
            key = self.dedup_key(run, lead)
            if self._existing_valid(path, key):
                log.debug("GFS duplicate skipped: %s", path)
                continue
            try:
                data, transport = self._fetch_resource(run, lead, state)
                meta = {
                    "source": GFS_SOURCE,
                    "model": self.model,
                    "product": "forecast",
                    "format": "grib2",
                    "initialization_time_utc": _iso_utc(run),
                    "forecast_lead_hours": lead,
                    "valid_time_utc": _iso_utc(run + timedelta(hours=lead)),
                    "state": {"name": state.get("name"), "code": state.get("code")},
                    "bbox": state["bbox"],
                    "bronze_relative_path": str(path.relative_to(self.raw_dir.parent)),
                    **transport,
                }
                downloaded, archived = self._write_bronze(
                    path, data, meta, dedup_key=key, ec=ec
                )
                if downloaded:
                    log.info("GFS ingested %s (%d bytes, %s)", path.name, len(data), transport["backend"])
                if archived:
                    log.warning("Archived corrupt/partial GFS file: %s", archived)
                meta.update({
                    "size_bytes": len(data),
                    "sha256": _sha256_bytes(data),
                    "ingestion_timestamp_utc": _iso_utc(self.now_fn().astimezone(timezone.utc)),
                    "status": "downloaded" if downloaded else "duplicate_skipped",
                })
                entries.append(meta)
            except Exception as exc:
                failures.append(f"f{lead:03d}/{state.get('code')}: {exc}")
                log.warning("GFS fetch failed for %s f%03d %s: %s",
                            _iso_utc(run), lead, state.get("code"), exc)
                try:
                    _archive_incomplete(path.with_name(path.name + ".part"),
                                        now=self.now_fn().astimezone(timezone.utc))
                except OSError:
                    pass

        if entries or failures:
            self._update_manifest(entries)
        if failures and not entries:
            raise IngestionError("; ".join(failures[:5]))
        return run_dir

    def ingest_all(
        self,
        *,
        states: Iterable[Mapping[str, Any]] | None = None,
        start_utc: str | datetime | None = None,
        end_utc: str | datetime | None = None,
        runs: Iterable[str | datetime] | None = None,
        max_lead_hours: int | None = None,
        strict: bool = False,
    ) -> dict[str, Any]:
        """Orchestrate configured runs, lead times, and states.

        When ``strict=True``, any unavailable or failed file raises
        ``IngestionError`` after processing; otherwise failures are recorded
        in ``gfs_manifest.json`` and returned in the summary.
        """
        state_list = list(states) if states is not None else []
        if not state_list:
            raise IngestionError("No states supplied for GFS ingestion")
        target_end = _parse_utc(end_utc) if end_utc is not None else None
        if runs is not None:
            run_list = [_parse_utc(r) for r in runs]
        else:
            if start_utc is None or target_end is None:
                raise IngestionError("ingest_all requires start_utc and end_utc unless runs is given")
            run_list = self.plan_runs(start_utc, target_end)

        ec = _get_eccodes() if self.ingestion_cfg.get("validate_grib_messages", True) else None
        summary: dict[str, Any] = {
            "planned_runs": [_iso_utc(r) for r in run_list],
            "downloaded": 0, "skipped": 0, "unavailable": [], "errors": [],
        }
        entries: list[dict[str, Any]] = []

        for run in run_list:
            leads = self.plan_lead_hours(run, target_end, max_lead_hours=max_lead_hours)
            for state in state_list:
                for lead in leads:
                    path = self.bronze_path(run, lead, state)
                    key = self.dedup_key(run, lead)
                    if self._existing_valid(path, key):
                        summary["skipped"] += 1
                        continue
                    try:
                        data, transport = self._fetch_resource(run, lead, state)
                        meta = {
                            "source": GFS_SOURCE,
                            "model": self.model,
                            "product": "forecast",
                            "format": "grib2",
                            "initialization_time_utc": _iso_utc(run),
                            "forecast_lead_hours": lead,
                            "valid_time_utc": _iso_utc(run + timedelta(hours=lead)),
                            "state": {"name": state.get("name"), "code": state.get("code")},
                            "bbox": state["bbox"],
                            "bronze_relative_path": str(path.relative_to(self.raw_dir.parent)),
                            **transport,
                        }
                        downloaded, archived = self._write_bronze(
                            path, data, meta, dedup_key=key, ec=ec
                        )
                        if downloaded:
                            summary["downloaded"] += 1
                            log.info("GFS ingested %s (%d bytes, %s)",
                                     path.name, len(data), transport["backend"])
                        else:
                            summary["skipped"] += 1
                        if archived:
                            log.warning("Archived corrupt/partial GFS file: %s", archived)
                        entries.append({**meta, "status": "downloaded" if downloaded else "duplicate_skipped"})
                    except GFSUnavailableError as exc:
                        summary["unavailable"].append({
                            "init_time_utc": _iso_utc(run), "lead_hours": lead,
                            "state": state.get("code"), "reason": str(exc),
                        })
                        log.warning("GFS unavailable: %s", exc)
                    except Exception as exc:
                        summary["errors"].append({
                            "init_time_utc": _iso_utc(run), "lead_hours": lead,
                            "state": state.get("code"), "reason": str(exc),
                        })
                        log.error("GFS ingestion error: %s", exc)
                        try:
                            _archive_incomplete(path.with_name(path.name + ".part"),
                                                now=self.now_fn().astimezone(timezone.utc))
                        except OSError:
                            pass
                    if entries and len(entries) >= 25:
                        self._update_manifest(entries, unavailable=summary["unavailable"],
                                              errors=summary["errors"])
                        entries = []

        if entries or summary["unavailable"] or summary["errors"]:
            self._update_manifest(entries, unavailable=summary["unavailable"],
                                  errors=summary["errors"])
        if strict and (summary["unavailable"] or summary["errors"]):
            raise IngestionError(
                f"GFS ingestion had {len(summary['unavailable'])} unavailable "
                f"and {len(summary['errors'])} failed files"
            )
        return summary


def _load_settings(config_path: str | Path | None = None) -> Any:
    from india_weather.config import load_settings
    return load_settings(config_path)


def main(argv: list[str] | None = None) -> int:
    import argparse
    import sys

    parser = argparse.ArgumentParser(description="Ingest NOAA GFS 0.25-degree GRIB2 forecasts")
    parser.add_argument("--config", help="Path to settings.yaml")
    parser.add_argument("--start-date", help="Override scope.time_window.start_date (YYYY-MM-DD)")
    parser.add_argument("--end-date", help="Override scope.time_window.end_date (YYYY-MM-DD)")
    parser.add_argument("--states", help="Comma-separated state codes (e.g. MH,GA,SK)")
    parser.add_argument("--runs", type=int, help="Limit to the first N initialization runs")
    parser.add_argument("--max-lead", type=int, help="Cap forecast lead hours (e.g. 6 for smoke test)")
    parser.add_argument("--backend", choices=["auto", "nomads", "aws_s3"], help="Override GFS backend")
    parser.add_argument("--dry-run", action="store_true", help="Print the ingestion plan without downloading")
    parser.add_argument("--strict", action="store_true", help="Exit nonzero if any file is unavailable/failed")
    args = parser.parse_args(argv)

    settings = _load_settings(args.config)
    source_config = dict(settings.gfs)
    if args.backend:
        ingestion = dict(source_config.get("ingestion") or {})
        ingestion["backend"] = args.backend
        source_config["ingestion"] = ingestion
    ingestor = GFSIngestor(source_config, settings.raw_dir)

    states = settings.states
    if args.states:
        wanted = {s.strip().upper() for s in args.states.split(",") if s.strip()}
        states = [s for s in states if str(s.get("code", "")).upper() in wanted]
        if not states:
            parser.error(f"No configured states match {args.states!r}")
    window = settings.time_window
    start_utc = f"{args.start_date or window['start_date']}T00:00:00Z"
    end_utc = f"{args.end_date or window['end_date']}T23:00:00Z"
    runs = ingestor.plan_runs(start_utc, end_utc)
    if args.runs is not None:
        runs = runs[:max(0, args.runs)]
    if args.dry_run:
        print(f"GFS backend: {ingestor.ingestion_cfg['backend']}")
        for run in runs:
            leads = ingestor.plan_lead_hours(run, end_utc, max_lead_hours=args.max_lead)
            print(f"  run={run:%Y%m%d%H} leads={len(leads)} (f{leads[0]:03d}..f{leads[-1]:03d}) "
                  f"states={','.join(str(s['code']) for s in states)}")
        return 0

    try:
        summary = ingestor.ingest_all(
            states=states, start_utc=start_utc, end_utc=end_utc,
            runs=runs, max_lead_hours=args.max_lead, strict=args.strict,
        )
    except IngestionError as exc:
        print(f"GFS ingestion failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps({
        "planned_runs": summary["planned_runs"],
        "downloaded": summary["downloaded"],
        "skipped": summary["skipped"],
        "unavailable": len(summary["unavailable"]),
        "errors": len(summary["errors"]),
        "manifest": str(ingestor.manifest_path),
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
