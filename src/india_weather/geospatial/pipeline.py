"""End-to-end geospatial pipeline: Silver grid -> Gold district/state Parquet.

Reads Silver hourly grid Parquet (``data/processed/silver/**/*.parquet``),
builds cell/district and cell/state area weights in EPSG:7755, aggregates
hourly area-weighted values, validates coverage, and atomically writes:

    district_weather.parquet
    state_weather.parquet
    spatial_weights.parquet      (district + state weight rows)
    spatial_manifest.json        (methodology, boundary/grid versions, counts)

Usage:
    python -m india_weather.geospatial.pipeline \
        --district-boundaries data/external/india_districts.geojson \
        --state MH,GA,SK
"""

from __future__ import annotations

import argparse
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pandas as pd

from india_weather.config import load_settings
from india_weather.geospatial.aggregate import aggregate_grid_to_geographies, validate_coverage
from india_weather.geospatial.boundaries import (
    AREA_CRS,
    filter_states,
    load_boundaries_pair,
)
from india_weather.geospatial.weights import compute_weights, grid_cells_from_frame
from india_weather.processing.normalize import SILVER_COLUMNS
from india_weather.utils.exceptions import ProcessingError
from india_weather.utils.logging import get_logger, setup_logging

log = get_logger(__name__)

METHODOLOGY = (
    "area_weighted_intersection: cells intersected with boundaries in "
    "equal-area EPSG:7755; scalars sum(w*x)/sum(w_valid); wind vector-mean "
    "then speed/dir recomputed; offshore cell parts clipped to land polygon; "
    "no-intersection geographies use nearest-cell-centre fallback (flagged)"
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def read_silver(silver_dir: str | Path) -> pd.DataFrame:
    """Read all Silver Parquet files under ``silver_dir`` into one frame."""
    root = Path(silver_dir)
    if not root.is_dir():
        raise ProcessingError(f"Silver directory not found: {root}")
    files = sorted(p for p in root.rglob("*.parquet") if not p.name.endswith(".part"))
    if not files:
        raise ProcessingError(f"No Silver parquet files under {root}")
    frames = [pd.read_parquet(f) for f in files]
    df = pd.concat(frames, ignore_index=True)
    missing = [c for c in ("latitude", "longitude", "valid_time_utc", "source")
               if c not in df.columns]
    if missing:
        raise ProcessingError(f"Silver data lacks required columns: {missing}")
    df["valid_time_utc"] = pd.to_datetime(df["valid_time_utc"], utc=True)
    log.info("Read %d Silver files, %d rows", len(files), len(df))
    return df


def _atomic_write_parquet(df: pd.DataFrame, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name(path.name + ".part")
    try:
        df.to_parquet(part, engine="pyarrow", index=False, compression="zstd")
        os.replace(part, path)
    finally:
        if part.exists():
            part.unlink()


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name(path.name + ".part")
    part.write_text(json.dumps(payload, indent=2, sort_keys=True, default=str), encoding="utf-8")
    os.replace(part, path)


def build_gold(
    silver: pd.DataFrame,
    districts: Any,
    states: Any,
    *,
    out_dir: str | Path,
    boundary_version: str = "unversioned",
    area_crs: str = AREA_CRS,
    low_coverage_threshold: float = 0.5,
    min_coverage_fraction: float = 0.5,
    fallback_below_coverage: float = 0.0,
    nearest_fallback: bool = True,
    nearest_max_distance_km: float | None = 50.0,
    expected_times: Any = None,
    strict: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Build district/state weather + weights from a Silver frame in memory."""
    out_dir = Path(out_dir)
    cell_frames = grid_cells_from_frame(silver)
    weight_frames: list[pd.DataFrame] = []
    district_outputs: list[pd.DataFrame] = []
    state_outputs: list[pd.DataFrame] = []

    for grid_key, cells in sorted(cell_frames.items(), key=lambda kv: str(kv[0])):
        grid_meta = dict(zip(("source", "model", "state_code"), grid_key))
        state_filter = [grid_meta.get("state_code")] if grid_meta.get("state_code") else None
        d_bnd = filter_states(districts, state_filter) if state_filter else districts
        s_bnd = filter_states(states, state_filter) if state_filter else states
        for level, bnd, sink in (("district", d_bnd, district_outputs),
                                 ("state", s_bnd, state_outputs)):
            w = compute_weights(
                bnd, cells, geo_level=level, area_crs=area_crs,
                boundary_version=boundary_version,
                fallback_below_coverage=fallback_below_coverage,
                nearest_fallback=nearest_fallback,
                nearest_max_distance_km=nearest_max_distance_km,
            )
            for col, val in grid_meta.items():
                w[col] = val
            weight_frames.append(w)
            sub = silver
            for col, val in grid_meta.items():
                if col in sub.columns:
                    sub = sub[sub[col] == val]
            agg = aggregate_grid_to_geographies(
                sub, w, geo_level=level, low_coverage_threshold=low_coverage_threshold,
            )
            sink.append(agg)

    if not district_outputs or not state_outputs:
        raise ProcessingError("Geospatial aggregation produced no district/state outputs")
    district_df = pd.concat(district_outputs, ignore_index=True)
    state_df = pd.concat(state_outputs, ignore_index=True)
    weights_df = pd.concat(weight_frames, ignore_index=True)

    if expected_times is None:
        expected_times = sorted(silver["valid_time_utc"].unique())
    # Expected hours differ per forecast run/reanalysis version: build the
    # per-(source, product, version, run) time sets from the Silver input.
    by_group: dict[tuple[Any, ...], list[Any]] = {}
    for (src, prod, ver, run), grp in silver.groupby(
        ["source", "product", "version", "run_time_utc"], dropna=False, sort=True
    ):
        by_group[(src, prod, ver, str(run))] = sorted(grp["valid_time_utc"].unique())
    d_report, d_summary = validate_coverage(
        district_df, districts["geo_id"].astype(str),
        expected_times=expected_times, expected_times_by_group=by_group,
        expected_geo_names=dict(zip(districts["geo_id"].astype(str), districts["geo_name"].astype(str))),
        min_coverage_fraction=min_coverage_fraction, geo_level="district",
    )
    s_report, s_summary = validate_coverage(
        state_df, states["geo_id"].astype(str),
        expected_times=expected_times, expected_times_by_group=by_group,
        expected_geo_names=dict(zip(states["geo_id"].astype(str), states["geo_name"].astype(str))),
        min_coverage_fraction=min_coverage_fraction, geo_level="state",
    )
    if strict and not (d_summary["ok"] and s_summary["ok"]):
        raise ProcessingError(
            f"Geospatial coverage validation failed: district={d_summary} state={s_summary}"
        )

    manifest: dict[str, Any] = {
        "methodology": METHODOLOGY,
        "boundary_version": boundary_version,
        "area_crs": area_crs,
        "generated_at_utc": _utc_now_iso(),
        "silver_rows": int(len(silver)),
        "silver_columns": [c for c in SILVER_COLUMNS if c in silver.columns],
        "district_rows": int(len(district_df)),
        "state_rows": int(len(state_df)),
        "weight_rows": int(len(weights_df)),
        "district_validation": d_summary,
        "state_validation": s_summary,
        "district_validation_rows": d_report.to_dict("records"),
        "state_validation_rows": s_report.to_dict("records"),
        "notes": [
            "Coastal: cell parts outside the district (land) polygon are clipped away.",
            "Mountainous: no DEM/lapse correction (no elevation in Silver); "
            "smaller_than_cell / low_coverage flags mark under-resolved districts.",
            "Missing intersections use the flagged nearest-cell fallback or stay missing.",
        ],
    }
    if not dry_run:
        _atomic_write_parquet(district_df, out_dir / "district_weather.parquet")
        _atomic_write_parquet(state_df, out_dir / "state_weather.parquet")
        _atomic_write_parquet(weights_df, out_dir / "spatial_weights.parquet")
        _atomic_write_json(out_dir / "spatial_manifest.json", manifest)
    manifest["outputs"] = {
        "district": str(out_dir / "district_weather.parquet"),
        "state": str(out_dir / "state_weather.parquet"),
        "weights": str(out_dir / "spatial_weights.parquet"),
    }
    return manifest


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Aggregate Silver hourly grids to district/state Parquet."
    )
    parser.add_argument("--config", default=None)
    parser.add_argument("--silver-dir", default=None)
    parser.add_argument("--district-boundaries", default=None)
    parser.add_argument("--state-boundaries", default=None)
    parser.add_argument("--out-dir", default=None)
    parser.add_argument("--boundary-version", default=None)
    parser.add_argument("--area-crs", default=None)
    parser.add_argument("--state", default=None, help="Comma-separated state codes, e.g. MH,GA,SK")
    parser.add_argument("--strict", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--json", action="store_true")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    settings = load_settings(args.config)
    setup_logging(settings.logging, base_dir=settings.project_root)
    geography = settings.section("geography")
    aggregation = settings.section("processing").get("aggregation", {})
    silver_dir = args.silver_dir or (settings.processed_dir / "silver")
    out_dir = Path(args.out_dir) if args.out_dir else settings.processed_dir / "gold"
    district_path = args.district_boundaries or geography.get("boundary_file")
    state_path = args.state_boundaries or geography.get("state_boundary_file")
    if state_path and not Path(state_path).is_file():
        state_path = None  # dissolve from districts instead
    boundary_version = args.boundary_version or str(geography.get("boundary_version", "unversioned"))
    area_crs = args.area_crs or str(geography.get("area_crs", AREA_CRS))
    state_codes = (
        [s.strip().upper() for s in args.state.split(",") if s.strip()]
        if args.state else settings.state_codes
    )
    low_cov = float(aggregation.get("low_coverage_threshold", aggregation.get("min_coverage_fraction", 0.5)))
    min_cov = float(aggregation.get("min_coverage_fraction", 0.5))
    nearest = bool(aggregation.get("nearest_fallback", True))
    max_dist = aggregation.get("nearest_fallback_max_distance_km", 50.0)

    silver = read_silver(silver_dir)
    districts, states = load_boundaries_pair(
        district_path, state_path, boundary_version=boundary_version,
        boundary_source=str(geography.get("source", "")),
    )
    districts = filter_states(districts, state_codes)
    states = filter_states(states, state_codes)
    manifest = build_gold(
        silver, districts, states, out_dir=out_dir,
        boundary_version=boundary_version, area_crs=area_crs,
        low_coverage_threshold=low_cov, min_coverage_fraction=min_cov,
        nearest_fallback=nearest,
        nearest_max_distance_km=float(max_dist) if max_dist is not None else None,
        strict=args.strict, dry_run=args.dry_run,
    )
    if args.json:
        print(json.dumps(manifest, indent=2, default=str))
    else:
        print("Geospatial aggregation")
        print(f"  Districts: {manifest['districtrows'] if False else manifest['district_rows']} rows  "
              f"States: {manifest['state_rows']} rows  Weights: {manifest['weight_rows']} rows")
        print(f"  District validation ok: {manifest['district_validation']['ok']}  "
              f"State validation ok: {manifest['state_validation']['ok']}")
        if not args.dry_run:
            print(f"  Wrote: {manifest['outputs']}")
    ok = manifest["district_validation"]["ok"] and manifest["state_validation"]["ok"]
    return 0 if (ok or not args.strict) else 1


if __name__ == "__main__":
    raise SystemExit(main())
