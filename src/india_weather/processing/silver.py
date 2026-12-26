"""Build standardized hourly grid-level Silver Parquet datasets from Bronze.

Discovers ERA5 NetCDF and GFS GRIB2 Bronze files with their ``.meta.json``
sidecars, normalizes each file with :mod:`india_weather.processing.normalize`,
and writes immutable partitioned Parquet files plus normalization sidecars.

Re-running is idempotent: an output Parquet file whose sidecar matches the
input Bronze SHA-256 and normalization options is skipped. Older forecast runs
and revised reanalysis versions never overwrite each other.

Usage:
    python -m india_weather.processing.silver --dry-run
    python -m india_weather.processing.silver --source GFS --state MH
    python -m india_weather.processing.silver --strict
"""

from __future__ import annotations

import argparse
import json
import os
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

import pandas as pd

from india_weather.config import load_settings
from india_weather.processing import normalize as norm
from india_weather.processing.readers import read_era5
from india_weather.utils.exceptions import ProcessingError
from india_weather.utils.logging import get_logger, setup_logging

log = get_logger(__name__)

PARQUET_COMPRESSION = "zstd"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _read_sidecar(bronze: Path) -> dict[str, Any]:
    sidecar = Path(str(bronze) + ".meta.json")
    if not sidecar.is_file():
        raise ProcessingError(f"Missing Bronze sidecar for {bronze}")
    try:
        return json.loads(sidecar.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ProcessingError(f"Unreadable Bronze sidecar {sidecar}: {exc}") from exc


def discover_bronze(raw_dir: str | Path, *, strict: bool = False) -> list[dict[str, Any]]:
    """Return sorted Bronze file descriptors for ERA5 and GFS.

    Files without a ``.meta.json`` sidecar are skipped (logged as warnings) or
    raise :class:`ProcessingError`` when ``strict=True``, since provenance and
    SHA-256 are required for Silver output.
    """
    raw_dir = Path(raw_dir)
    found: list[dict[str, Any]] = []
    for source, subdir, ext in (("ERA5", "era5", ".nc"), ("GFS", "gfs", ".grib2")):
        root = raw_dir / subdir
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("*" + ext)):
            if not path.is_file() or ".incomplete" in path.name or path.name.endswith(".part"):
                continue
            sidecar = Path(str(path) + ".meta.json")
            if not sidecar.is_file():
                if strict:
                    raise ProcessingError(f"Bronze file without sidecar: {path}")
                log.warning("Skipping Bronze file without sidecar: %s", path)
                continue
            found.append({"source": source, "path": path, "sidecar": sidecar})
    return found


def silver_output_paths(
    processed_dir: str | Path,
    source: str,
    product: str,
    state_code: str,
    bronze_path: Path,
    *,
    version: str,
    accumulation_mode: str,
) -> tuple[Path, Path]:
    """Immutable Silver Parquet path and normalization sidecar for one Bronze file."""
    code = state_code or "UNKNOWN"
    folder = (
        Path(processed_dir) / "silver"
        / f"source={source.upper()}"
        / f"product={product}"
        / f"state_code={code}"
        / f"version={version}"
    )
    if accumulation_mode != "hourly_totals":
        stem = f"{bronze_path.stem}__{accumulation_mode}"
    else:
        stem = bronze_path.stem
    parquet = folder / f"{stem}.parquet"
    return parquet, Path(str(parquet) + ".meta.json")


def _atomic_write_parquet(df: pd.DataFrame, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name(path.name + ".part")
    try:
        df.to_parquet(part, engine="pyarrow", index=False, compression=PARQUET_COMPRESSION)
        os.replace(part, path)
    finally:
        if part.exists():
            part.unlink()


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name(path.name + ".part")
    part.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(part, path)


def _already_current(
    parquet: Path, sidecar: Path, *, bronze_sha: str, accumulation_mode: str
) -> bool:
    if not parquet.is_file() or not sidecar.is_file():
        return False
    try:
        meta = json.loads(sidecar.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return (
        meta.get("bronze_sha256") == bronze_sha
        and meta.get("accumulation_mode") == accumulation_mode
        and meta.get("row_count") is not None
    )


def _flag_summary(df: pd.DataFrame) -> dict[str, int]:
    counts: Counter[str] = Counter()
    for flags in df["qc_flags"]:
        counts.update(flags)
    return dict(sorted(counts.items()))


def build_silver(
    raw_dir: str | Path,
    processed_dir: str | Path,
    *,
    source: str | None = None,
    state: str | None = None,
    accumulation_mode: str = "hourly_totals",
    dry_run: bool = False,
    strict: bool = False,
) -> dict[str, Any]:
    """Normalize all discovered Bronze files into Silver Parquet datasets.

    ``state`` filters by state code (e.g. ``MH``) from the Bronze sidecar.
    ``accumulation_mode`` applies to ERA5 (``hourly_totals`` or
    ``cumulative_diff``); GFS always uses its GRIB step semantics.
    """
    if accumulation_mode not in ("hourly_totals", "cumulative_diff"):
        raise ProcessingError(f"Unsupported accumulation_mode={accumulation_mode!r}")
    entries = discover_bronze(raw_dir, strict=strict)
    if source:
        wanted = source.upper()
        entries = [e for e in entries if e["source"] == wanted]
    if state:
        wanted_states = {s.strip().upper() for s in state.split(",") if s.strip()}
        filtered: list[dict[str, Any]] = []
        for entry in entries:
            meta = _read_sidecar(entry["path"])
            code = str((meta.get("state") or {}).get("code") or meta.get("state_code") or "")
            if code.upper() in wanted_states:
                filtered.append(entry)
        entries = filtered

    # Order ERA5 by (state, version, start time) so cumulative_diff can carry
    # the last raw value across adjacent Bronze chunks.
    def sort_key(entry: dict[str, Any]) -> tuple[str, str, str, str]:
        meta = _read_sidecar(entry["path"])
        code = str((meta.get("state") or {}).get("code") or meta.get("state_code") or "")
        version = str(meta.get("version") or "")
        window = str((meta.get("window") or {}).get("start_utc") or "")
        return (entry["source"], code, version, window or entry["path"].name)

    entries.sort(key=sort_key)
    carry_by_key: dict[tuple[str, str], dict[str, tuple[pd.Timestamp, Any]]] = {}

    summary: dict[str, Any] = {
        "source": source or "ALL",
        "state": state or "ALL",
        "accumulation_mode": accumulation_mode,
        "discovered": len(entries),
        "written": 0,
        "skipped": 0,
        "rows_written": 0,
        "outputs": [],
        "errors": [],
        "generated_at_utc": _utc_now_iso(),
    }

    for entry in entries:
        bronze: Path = entry["path"]
        src = entry["source"]
        try:
            meta = _read_sidecar(bronze)
            code = str((meta.get("state") or {}).get("code") or meta.get("state_code") or "")
            version = str(meta.get("version") or ("gfs_oper" if src == "GFS" else "era5_final"))
            product = "forecast" if src == "GFS" else "reanalysis"
            bronze_sha = str(meta.get("sha256", ""))
            out_parquet, out_sidecar = silver_output_paths(
                processed_dir, src, product, code, bronze,
                version=version, accumulation_mode=accumulation_mode,
            )
            sidecar_mode = accumulation_mode if src == "ERA5" else "grib_step_semantics"
            if not dry_run and _already_current(
                out_parquet, out_sidecar,
                bronze_sha=bronze_sha, accumulation_mode=sidecar_mode,
            ):
                summary["skipped"] += 1
                log.debug("Silver duplicate skipped: %s", out_parquet)
                continue
            if dry_run:
                summary["outputs"].append(str(out_parquet))
                continue

            carry_key = (code, version)
            if src == "ERA5":
                bundle = read_era5(bronze)
                # Only carry over when chunks are contiguous (<= 1h apart).
                carry = carry_by_key.get(carry_key, {})
                for key, (last_time, _) in list(carry.items()):
                    if (bundle.valid_times[0] - last_time).total_seconds() > 3600.0:
                        carry.pop(key, None)
                df = norm.normalize_bundle(
                    bundle, metadata=meta, accumulation_mode=accumulation_mode,
                    previous_cumulative=carry,
                )
                if accumulation_mode == "cumulative_diff":
                    carry_by_key[carry_key] = norm.cumulative_carry(bundle)
            else:
                df = norm.normalize_gfs(bronze, metadata=meta, version=version)

            _atomic_write_parquet(df, out_parquet)
            _atomic_write_json(out_sidecar, {
                "schema_version": 1,
                "bronze_path": str(bronze),
                "bronze_sha256": bronze_sha,
                "source": src,
                "model": str(meta.get("model") or ("gfs_0p25" if src == "GFS" else "era5_single_levels")),
                "product": product,
                "version": version,
                "state_code": code,
                "accumulation_mode": accumulation_mode if src == "ERA5" else "grib_step_semantics",
                "row_count": int(len(df)),
                "valid_time_min_utc": str(df["valid_time_utc"].min()),
                "valid_time_max_utc": str(df["valid_time_utc"].max()),
                "run_time_utc": str(meta.get("initialization_time_utc")) if src == "GFS" else None,
                "ingested_at_utc": _utc_now_iso(),
                "raw_units": json.loads(df["raw_units"].iloc[0]) if len(df) else {},
                "qc_flag_counts": _flag_summary(df),
                "columns": list(df.columns),
            })
            summary["written"] += 1
            summary["rows_written"] += int(len(df))
            summary["outputs"].append(str(out_parquet))
            log.info("Silver wrote %s (%d rows)", out_parquet, len(df))
        except Exception as exc:
            msg = f"{bronze}: {exc}"
            summary["errors"].append(msg)
            log.warning("Silver normalization failed for %s: %s", bronze, exc)
            if strict:
                raise ProcessingError(msg) from exc
    return summary


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Build Silver hourly grid Parquet from Bronze.")
    parser.add_argument("--config", default=None)
    parser.add_argument("--raw-dir", default=None)
    parser.add_argument("--processed-dir", default=None)
    parser.add_argument("--source", choices=["ERA5", "GFS"], default=None)
    parser.add_argument("--state", default=None, help="Comma-separated state codes, e.g. MH,GA,SK")
    parser.add_argument(
        "--accumulation-mode", choices=["hourly_totals", "cumulative_diff"],
        default="hourly_totals", help="ERA5 accumulation interpretation",
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--strict", action="store_true")
    parser.add_argument("--json", action="store_true")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    settings = load_settings(args.config)
    setup_logging(settings.logging, base_dir=settings.project_root)
    raw_dir = args.raw_dir or settings.raw_dir
    processed_dir = args.processed_dir or settings.processed_dir
    summary = build_silver(
        raw_dir, processed_dir, source=args.source, state=args.state,
        accumulation_mode=args.accumulation_mode,
        dry_run=args.dry_run, strict=args.strict,
    )
    if args.json:
        print(json.dumps(summary, indent=2))
    else:
        print("Silver hourly grid build")
        print(f"  Discovered: {summary['discovered']}  Written: {summary['written']}  "
              f"Skipped: {summary['skipped']}  Rows: {summary['rows_written']}")
        if summary["errors"]:
            for err in summary["errors"]:
                print(f"  [ERROR] {err}")
    return 0 if not summary["errors"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
