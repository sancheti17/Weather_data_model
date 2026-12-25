#!/usr/bin/env python3
"""Offline validation of NOAA GFS Bronze-layer downloads.

Checks that every planned (run x lead x state) GRIB2 file has intact bytes,
matching SHA-256 checksum and sidecar metadata with the expected dedup key,
initialization time, lead time, valid time and GRIB2 variable inventory.
Never contacts NOAA.

Usage:
    python scripts/validate_gfs.py
    python scripts/validate_gfs.py --strict --json
    python scripts/validate_gfs.py --state MH --runs 2 --max-lead 6
    python scripts/validate_gfs.py --no-check-grib
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import timedelta
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from india_weather.config import load_settings  # noqa: E402
from india_weather.ingestion.gfs_ingestor import (  # noqa: E402
    GFSIngestor,
    _describe_grib_messages,
    _get_eccodes,
    _iso_utc,
    _sha256_file,
)
from india_weather.utils.logging import setup_logging  # noqa: E402


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Validate GFS Bronze files offline.")
    parser.add_argument("--config", default=str(REPO_ROOT / "config" / "settings.yaml"))
    parser.add_argument("--raw-dir", default=None, help="Override storage.raw_dir")
    parser.add_argument("--state", action="append", help="Filter by state code or name (repeatable)")
    parser.add_argument("--runs", type=int, help="Limit to the first N initialization runs")
    parser.add_argument("--max-lead", type=int, help="Cap forecast lead hours for the check")
    parser.add_argument("--strict", action="store_true", help="Fail if any expected file is missing")
    parser.add_argument("--no-check-grib", action="store_true", help="Skip GRIB2 message decoding")
    parser.add_argument("--json", action="store_true", help="Print JSON report")
    return parser.parse_args(argv)


def check_one(
    ingestor: GFSIngestor,
    run,
    lead: int,
    state: dict,
    *,
    check_grib: bool,
    ec,
) -> dict:
    path = ingestor.bronze_path(run, lead, state)
    sidecar = ingestor._sidecar_path(path)
    report: dict = {
        "state": state.get("code"),
        "init_time_utc": _iso_utc(run),
        "lead_hours": lead,
        "valid_time_utc": _iso_utc(run + timedelta(hours=lead)),
        "path": str(path),
        "exists": path.is_file(),
        "sidecar_present": sidecar.is_file(),
        "valid": False,
        "issues": [],
    }
    if not report["exists"]:
        report["issues"].append("Missing GRIB2 file")
        return report
    if not report["sidecar_present"]:
        report["issues"].append("Missing sidecar metadata")
        return report

    try:
        meta = json.loads(sidecar.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        report["issues"].append("Sidecar metadata is unreadable")
        return report

    expected_key = ingestor.dedup_key(run, lead)
    for field, expected in (
        ("source", "GFS"),
        ("model", ingestor.model),
        ("initialization_time_utc", report["init_time_utc"]),
        ("forecast_lead_hours", lead),
        ("valid_time_utc", report["valid_time_utc"]),
        ("dedup_key", expected_key),
    ):
        if meta.get(field) != expected:
            report["issues"].append(f"Sidecar {field}={meta.get(field)!r}, expected {expected!r}")

    try:
        actual_size = path.stat().st_size
        actual_sha = _sha256_file(path)
    except OSError as exc:
        report["issues"].append(f"Cannot read GRIB2 file: {exc}")
        return report
    if actual_size != meta.get("size_bytes"):
        report["issues"].append(f"Size mismatch: {actual_size} != {meta.get('size_bytes')}")
    if actual_sha != meta.get("sha256"):
        report["issues"].append("SHA-256 checksum mismatch")

    if check_grib:
        try:
            descriptors = _describe_grib_messages(
                ec, path.read_bytes(),
                expected_variables=ingestor.variables,
                lead_hours=lead,
            )
            report["grib_messages"] = len(descriptors)
        except Exception as exc:
            report["issues"].append(f"GRIB2 validation failed: {exc}")

    report["valid"] = not report["issues"]
    return report


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    settings = load_settings(args.config)
    setup_logging(settings.logging, base_dir=settings.project_root)

    raw_dir = Path(args.raw_dir) if args.raw_dir else settings.raw_dir
    ingestor = GFSIngestor(settings.gfs, raw_dir)
    states = settings.states
    if args.state:
        wanted = {s.strip().lower() for s in args.state}
        states = [
            s for s in states
            if str(s.get("code", "")).lower() in wanted or str(s.get("name", "")).lower() in wanted
        ]
        if not states:
            print(f"No configured states match {args.state}", file=sys.stderr)
            return 2

    start_utc = f"{settings.time_window['start_date']}T00:00:00Z"
    end_utc = f"{settings.time_window['end_date']}T23:00:00Z"
    runs = ingestor.plan_runs(start_utc, end_utc)
    if args.runs is not None:
        runs = runs[:max(0, args.runs)]

    ec = _get_eccodes() if not args.no_check_grib else None
    results: list[dict] = []
    for run in runs:
        leads = ingestor.plan_lead_hours(run, end_utc, max_lead_hours=args.max_lead)
        for state in states:
            for lead in leads:
                results.append(check_one(ingestor, run, lead, state,
                                         check_grib=not args.no_check_grib, ec=ec))

    present = sum(r["exists"] for r in results)
    valid = sum(r["valid"] for r in results)
    missing = len(results) - present
    invalid = present - valid
    summary = {
        "source": "GFS",
        "model": ingestor.model,
        "backend": ingestor.ingestion_cfg["backend"],
        "expected_files": len(results),
        "present": present,
        "valid": valid,
        "missing": missing,
        "invalid": invalid,
        "files": results,
    }

    if args.json:
        print(json.dumps(summary, indent=2))
    else:
        print("GFS Bronze validation")
        print(f"  Model:    {summary['model']}  Backend: {summary['backend']}")
        print(f"  Window:   {start_utc} .. {end_utc}")
        print(f"  Runs:     {len(runs)}  States: {len(states)}")
        print(f"  Expected: {summary['expected_files']}  Present: {present}  Valid: {valid}")
        print(f"  Missing:  {missing}  Invalid: {invalid}")
        for r in results:
            if not r["valid"]:
                print(f"  [INVALID] {r['state']} {r['init_time_utc']} f{r['lead_hours']:03d}: "
                      f"{'; '.join(r['issues'])}")
        if not args.strict and missing:
            print("  Tip: run GFS ingestion to fetch missing files; use --strict to fail on missing.")

    return 0 if invalid == 0 and (not args.strict or missing == 0) else 1


if __name__ == "__main__":
    raise SystemExit(main())
