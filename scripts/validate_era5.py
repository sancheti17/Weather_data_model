#!/usr/bin/env python3
"""Offline validation of ERA5 Bronze-layer downloads.

Checks that every expected request (state x day/hour chunk) has an intact,
checksum-verified NetCDF file and sidecar metadata, with all required ERA5
variables present. Never contacts CDS and never prints credentials.

Usage:
    python scripts/validate_era5.py
    python scripts/validate_era5.py --strict --json
    python scripts/validate_era5.py --state MH --no-check-variables
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from india_weather.config import load_settings  # noqa: E402
from india_weather.ingestion.era5_ingestor import (  # noqa: E402
    ERA5Ingestor,
    _has_cds_credentials,
)
from india_weather.utils.logging import setup_logging  # noqa: E402


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Validate ERA5 Bronze files offline.")
    parser.add_argument("--config", default=str(REPO_ROOT / "config" / "settings.yaml"))
    parser.add_argument("--raw-dir", default=None, help="Override storage.raw_dir")
    parser.add_argument("--state", action="append", help="Filter by state code or name (repeatable)")
    parser.add_argument("--strict", action="store_true", help="Fail if any expected file is missing")
    parser.add_argument("--no-check-variables", action="store_true", help="Skip NetCDF variable inspection")
    parser.add_argument("--json", action="store_true", help="Print JSON report")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    settings = load_settings(args.config)
    setup_logging(settings.logging, base_dir=settings.project_root)

    raw_dir = Path(args.raw_dir) if args.raw_dir else settings.raw_dir
    ingestor = ERA5Ingestor(settings.era5, raw_dir, settings=settings)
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

    start, end = settings.start_utc, settings.end_utc
    prefer = str(settings.era5.get("revision_policy", {}).get("prefer", "era5_final"))
    version_order = [prefer] + [v for v in ("era5_final", "era5t") if v != prefer]

    def inspect(target: Path, sidecar: Path, variables: list[str]) -> tuple[dict, dict]:
        report = ingestor.validate_file(
            target,
            expected_variables=variables,
            check_variables=not args.no_check_variables,
        )
        meta: dict = {}
        if sidecar.is_file():
            try:
                meta = json.loads(sidecar.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                report["issues"].append("Sidecar metadata is unreadable")
                report["valid"] = False
        report["sidecar_present"] = sidecar.is_file()
        if not report["sidecar_present"] and report["exists"]:
            report["issues"].append("Missing sidecar metadata")
            report["valid"] = False
        return report, meta

    results: list[dict] = []
    for state in states:
        for win_start, win_end in ingestor._iter_windows(start, end):
            request = ingestor.build_request(state, win_start, win_end)
            candidates = []
            for version in version_order:
                target, sidecar, _ = ingestor._target_paths(
                    state, request, win_start, win_end, version=version
                )
                report, meta = inspect(target, sidecar, request["variables"])
                candidates.append((version, target, sidecar, report, meta))

            # Prefer the configured version when present and valid; fall back to
            # the other revision (e.g. ERA5T before final ERA5 is released).
            chosen = next(
                (c for c in candidates if c[3]["valid"]),
                candidates[0],
            )
            version, target, sidecar, report, meta = chosen
            report["state"] = state.get("code")
            report["start_utc"] = meta.get("window", {}).get("start_utc", win_start.isoformat())
            report["end_utc"] = meta.get("window", {}).get("end_utc", win_end.isoformat())
            report["version"] = meta.get("version", version)
            report["version_source"] = meta.get("version_source")
            other_versions = [
                c[4].get("version", c[0]) for c in candidates
                if c is not chosen and c[3]["valid"]
            ]
            report["other_valid_versions"] = other_versions
            results.append(report)

    present = sum(r["exists"] for r in results)
    valid = sum(r["valid"] for r in results)
    missing = len(results) - present
    invalid = present - valid
    summary = {
        "dataset": ingestor.source_config["dataset"],
        "expected_files": len(results),
        "present": present,
        "valid": valid,
        "missing": missing,
        "invalid": invalid,
        "cds_credentials_configured": _has_cds_credentials(),
        "files": results,
    }

    if args.json:
        print(json.dumps(summary, indent=2))
    else:
        print("ERA5 Bronze validation")
        print(f"  Dataset:  {summary['dataset']}")
        print(f"  Window:   {settings.time_window['start_utc']} .. {settings.time_window['end_utc']}")
        print(f"  Expected: {summary['expected_files']}  Present: {present}  Valid: {valid}")
        print(f"  Missing:  {missing}  Invalid: {invalid}")
        print(f"  CDS credentials configured: {'yes' if summary['cds_credentials_configured'] else 'no'}")
        for r in results:
            if not r["valid"]:
                print(f"  [INVALID] {r['state']} {r['start_utc']}: {'; '.join(r['issues'])}")
        if not args.strict and missing:
            print("  Tip: run ERA5 ingestion to fetch missing files; use --strict to fail on missing.")

    ok = invalid == 0 and (not args.strict or missing == 0)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
