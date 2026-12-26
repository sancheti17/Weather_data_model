"""Area-weighted aggregation of Silver grid rows to district/state hourly rows.

Scalars use ``sum(w_i * x_i) / sum(w_i)`` over finite cells only (weights are
renormalized per field, so a NaN cell never becomes a zero).  Wind is
aggregated as vector components (weighted mean U/V) and speed/direction are
recomputed — directions and speeds are never averaged directly.

Every output row carries the target grain
``(geo_type, geo_id, valid_time_utc, source, product, run_time_utc, version)``
plus spatial provenance: ``agg_method``, ``agg_methodology``,
``boundary_version``, ``area_crs``, ``coverage_fraction``,
``source_cell_count``, ``valid_cell_count`` and ``qc_flags``.
"""

from __future__ import annotations

from typing import Any, Iterable

import numpy as np
import pandas as pd

from india_weather.processing.transforms import (
    compute_wind_direction,
    compute_wind_speed,
)
from india_weather.utils.exceptions import ProcessingError
from india_weather.utils.logging import get_logger

log = get_logger(__name__)

SCALAR_FIELDS: tuple[str, ...] = (
    "t2m_c", "td2m_c", "rh_pct", "gust_ms", "precip_mm_hr", "ghi_wm2",
    "tcc_pct", "msl_hpa",
)
VECTOR_PAIRS: tuple[tuple[str, str, str, str | None], ...] = (
    ("u10_ms", "v10_ms", "wind10m_ms", "wind10m_dir_deg"),
    ("u100_ms", "v100_ms", "wind100m_ms", None),
)

GROUP_KEYS: tuple[str, ...] = (
    "geo_id", "valid_time_utc", "source", "model", "product", "version",
    "run_time_utc", "lead_hours", "state_code",
)

GOLD_COLUMNS: tuple[str, ...] = (
    "geo_type", "geo_id", "geo_name", "state_id", "state_code", "state_name",
    "valid_time_utc", "run_time_utc", "lead_hours",
    "source", "model", "product", "version", "ingested_at_utc",
    "t2m_c", "td2m_c", "rh_pct",
    "u10_ms", "v10_ms", "wind10m_ms", "wind10m_dir_deg",
    "u100_ms", "v100_ms", "wind100m_ms",
    "gust_ms", "precip_mm_hr", "ghi_wm2", "tcc_pct", "msl_hpa",
    "agg_method", "agg_methodology", "boundary_version", "area_crs",
    "coverage_fraction", "source_cell_count", "valid_cell_count",
    "qc_flags", "qc_flag_count",
)


def _present(df: pd.DataFrame, cols: Iterable[str]) -> list[str]:
    return [c for c in cols if c in df.columns]


def _weighted_mean(frame: pd.DataFrame, value_col: str, weight_col: str,
                   group_cols: list[str]) -> pd.Series:
    values = frame[value_col].astype(float)
    weights = frame[weight_col].astype(float)
    valid = np.isfinite(values) & np.isfinite(weights)
    tmp = frame[group_cols].copy()
    tmp["_num"] = values.where(valid, 0.0) * weights.where(valid, 0.0)
    tmp["_den"] = weights.where(valid, 0.0)
    sums = tmp.groupby(group_cols, sort=False, dropna=False)[["_num", "_den"]].sum()
    return sums["_num"] / sums["_den"].replace(0.0, np.nan)


def aggregate_grid_to_geographies(
    silver: pd.DataFrame,
    weights: pd.DataFrame,
    *,
    geo_level: str,
    low_coverage_threshold: float = 0.5,
) -> pd.DataFrame:
    """Aggregate Silver grid rows with a weight table for ``geo_level``.

    ``weights`` must contain the grid identity columns ``source``, ``model``,
    ``state_code``, ``latitude``, ``longitude`` (added by the pipeline) plus
    the columns from :func:`compute_weights`.
    """
    if geo_level not in ("district", "state"):
        raise ProcessingError(f"geo_level must be 'district' or 'state', got {geo_level!r}")
    if silver.empty:
        raise ProcessingError("Cannot aggregate an empty Silver frame")
    needed = ["valid_time_utc", "source", "product", "version", "latitude", "longitude"]
    missing = [c for c in needed if c not in silver.columns]
    if missing:
        raise ProcessingError(f"Silver frame lacks required columns: {missing}")
    for col in ("geo_id", "weight_normalized", "latitude", "longitude"):
        if col not in weights.columns:
            raise ProcessingError(f"Weights frame lacks required column: {col}")

    work = silver.copy()
    for col in ("model", "state_code"):
        if col not in work.columns:
            work[col] = ""
    if "run_time_utc" not in work.columns:
        work["run_time_utc"] = pd.NaT
    if "lead_hours" not in work.columns:
        work["lead_hours"] = np.nan
    if "ingested_at_utc" not in work.columns:
        work["ingested_at_utc"] = pd.NaT
    work["valid_time_utc"] = pd.to_datetime(work["valid_time_utc"], utc=True)

    wkeys = _present(weights, ["source", "model", "state_code"])
    join_keys = wkeys + ["latitude", "longitude"]
    merged = work.merge(weights, on=join_keys, how="inner", suffixes=("", "_w"))
    if merged.empty:
        raise ProcessingError(
            "No Silver cells matched the spatial weights; check grid/state/source alignment"
        )
    group_cols = ["geo_id"] + [c for c in GROUP_KEYS if c in merged.columns and c != "geo_id"]
    grouped = merged.groupby(group_cols, dropna=False, sort=True)

    out: dict[str, Any] = {}
    firsts = grouped.first(numeric_only=False)
    for col in ("geo_name", "state_id", "state_name", "boundary_version", "area_crs",
                "coverage_fraction", "agg_methodology"):
        out[col] = firsts[col] if col in firsts else pd.Series(np.nan, index=firsts.index)
    out["agg_method"] = grouped["agg_method"].agg(
        lambda s: "nearest" if (s == "nearest").any() else "area_weighted"
    )
    out["source_cell_count"] = grouped.size().astype("int64")
    out["valid_cell_count"] = grouped["t2m_c"].apply(
        lambda s: int(np.isfinite(s.astype(float)).sum())
    ) if "t2m_c" in merged.columns else 0

    for field in SCALAR_FIELDS:
        if field in merged.columns:
            out[field] = _weighted_mean(merged, field, "weight_normalized", group_cols)
    for u_col, v_col, speed_col, dir_col in VECTOR_PAIRS:
        if u_col in merged.columns and v_col in merged.columns:
            u_mean = _weighted_mean(merged, u_col, "weight_normalized", group_cols)
            v_mean = _weighted_mean(merged, v_col, "weight_normalized", group_cols)
            out[u_col] = u_mean
            out[v_col] = v_mean
            out[speed_col] = compute_wind_speed(
                u_mean.to_numpy(dtype="float64"), v_mean.to_numpy(dtype="float64")
            )
            if dir_col:
                out[dir_col] = compute_wind_direction(
                    u_mean.to_numpy(dtype="float64"), v_mean.to_numpy(dtype="float64")
                )
        elif speed_col in merged.columns:
            out[speed_col] = _weighted_mean(merged, speed_col, "weight_normalized", group_cols)

    result = pd.DataFrame(out).reset_index()
    result["geo_type"] = geo_level
    for col in GOLD_COLUMNS:
        if col not in result.columns:
            result[col] = np.nan
    if "ingested_at_utc" not in merged.columns:
        result["ingested_at_utc"] = pd.NaT
    else:
        result["ingested_at_utc"] = grouped["ingested_at_utc"].first().to_numpy()

    # QC flags: inherit Silver flags, add spatial diagnostics.
    silver_flags: dict[tuple[Any, ...], set[str]] = {}
    if "qc_flags" in merged.columns:
        for key, grp in merged.groupby(group_cols, dropna=False, sort=True):
            bag: set[str] = set()
            for flags in grp["qc_flags"]:
                if flags is None:
                    continue
                try:
                    bag.update(str(f) for f in flags)
                except TypeError:
                    if pd.notna(flags):
                        bag.add(str(flags))
            silver_flags[key] = bag

    def _spatial_flags(row: pd.Series) -> list[str]:
        key = tuple(row[c] for c in group_cols)
        flags = set(silver_flags.get(key, set()))
        coverage = row.get("coverage_fraction")
        if pd.notna(coverage) and float(coverage) < low_coverage_threshold:
            flags.add("low_spatial_coverage")
        if row.get("agg_method") == "nearest":
            flags.add("nearest_fallback")
        if int(row.get("valid_cell_count", 0)) == 0:
            flags.add("no_valid_cells")
        return sorted(flags)

    result["qc_flags"] = result.apply(_spatial_flags, axis=1)
    result["qc_flag_count"] = result["qc_flags"].map(len).astype("int16")
    for ts_col in ("valid_time_utc", "run_time_utc", "ingested_at_utc"):
        result[ts_col] = pd.to_datetime(result[ts_col], utc=True)
    sort_cols = [c for c in ("geo_id", "valid_time_utc", "source", "version", "run_time_utc")
                 if c in result.columns]
    return result[list(GOLD_COLUMNS)].sort_values(sort_cols).reset_index(drop=True)


# ---------------------------------------------------------------------------
# Coverage validation
# ---------------------------------------------------------------------------

VALIDATION_COLUMNS: tuple[str, ...] = (
    "geo_id", "geo_name", "state_code", "source", "product", "version",
    "run_time_utc", "expected_hours", "observed_hours", "missing_hours",
    "coverage_fraction", "agg_method", "status", "issues",
)


def validate_coverage(
    aggregated: pd.DataFrame,
    expected_geo_ids: Iterable[str],
    *,
    expected_times: Iterable[Any] | None = None,
    expected_times_by_group: dict[tuple[Any, ...], Iterable[Any]] | None = None,
    expected_geo_names: dict[str, str] | None = None,
    min_coverage_fraction: float = 0.5,
    geo_level: str = "district",
) -> tuple[pd.DataFrame, dict[str, Any]]:
    """Verify every expected geography has hourly coverage in ``aggregated``.

    Returns ``(report, summary)``.  Status is ``error`` for missing
    geographies/hours (when ``expected_times`` given), ``warning`` for low
    coverage or nearest fallback, else ``ok``.
    """
    expected_ids = [str(g) for g in expected_geo_ids]
    expected_set = set(expected_ids)
    names = expected_geo_names or {}
    observed_ids = set(aggregated["geo_id"].astype(str)) if not aggregated.empty and "geo_id" in aggregated else set()
    expected_index = (
        pd.DatetimeIndex(pd.to_datetime(list(expected_times), utc=True))
        if expected_times is not None else None
    )

    rows: list[dict[str, Any]] = []
    if aggregated.empty:
        groups: list[tuple[Any, ...]] = []
        frame = aggregated
    else:
        group_cols = [c for c in ("geo_id", "source", "product", "version", "run_time_utc")
                      if c in aggregated.columns]
        frame = aggregated
        groups = list(frame.groupby(group_cols, dropna=False, sort=True).groups.keys())

    def _key_tuple(key: Any) -> tuple[Any, ...]:
        return key if isinstance(key, tuple) else (key,)

    group_cols = [c for c in ("geo_id", "source", "product", "version", "run_time_utc")
                  if not aggregated.empty and c in aggregated.columns]
    by_geo: dict[str, list[Any]] = {}
    if aggregated.empty:
        by_geo = {g: [] for g in expected_ids}
    else:
        for key in groups:
            by_geo.setdefault(str(_key_tuple(key)[0]), []).append(key)

    for geo_id in expected_ids:
        keys = by_geo.get(geo_id, [])
        if not keys:
            rows.append({
                "geo_id": geo_id, "geo_name": names.get(geo_id, ""),
                "state_code": "", "source": "", "product": "", "version": "",
                "run_time_utc": pd.NaT,
                "expected_hours": len(expected_index) if expected_index is not None else 0,
                "observed_hours": 0,
                "missing_hours": len(expected_index) if expected_index is not None else 0,
                "coverage_fraction": 0.0, "agg_method": "",
                "status": "error", "issues": ["missing_geography"],
            })
            continue
        for key in keys:
            tup = _key_tuple(key)
            mask = pd.Series(True, index=frame.index)
            meta: dict[str, Any] = {}
            for col, val in zip(group_cols, tup):
                if col == "geo_id":
                    mask &= frame[col].astype(str) == str(val)
                elif col == "run_time_utc":
                    mask &= frame[col].astype(str) == str(val)
                else:
                    mask &= frame[col] == val
                meta[col] = val
            sub = frame[mask]
            issues: list[str] = []
            observed = int(sub["valid_time_utc"].nunique()) if "valid_time_utc" in sub else 0
            group_expected = expected_index
            if expected_times_by_group:
                gkey = (meta.get("source", ""), meta.get("product", ""),
                        meta.get("version", ""), str(meta.get("run_time_utc", "")))
                if gkey in expected_times_by_group:
                    group_expected = pd.DatetimeIndex(
                        pd.to_datetime(list(expected_times_by_group[gkey]), utc=True)
                    )
            expected_hours = len(group_expected) if group_expected is not None else observed
            missing_hours = 0
            if group_expected is not None:
                present = set(pd.to_datetime(sub["valid_time_utc"], utc=True)) if not sub.empty else set()
                missing_hours = int(sum(t not in present for t in group_expected))
                if missing_hours:
                    issues.append("missing_hours")
            coverage = float(sub["coverage_fraction"].iloc[0]) if "coverage_fraction" in sub and not sub.empty else np.nan
            if pd.notna(coverage) and coverage < min_coverage_fraction:
                issues.append("low_spatial_coverage")
            agg = str(sub["agg_method"].iloc[0]) if "agg_method" in sub and not sub.empty else ""
            if agg == "nearest":
                issues.append("nearest_fallback")
            status = "error" if "missing_hours" in issues else ("warning" if issues else "ok")
            rows.append({
                "geo_id": geo_id,
                "geo_name": str(sub["geo_name"].iloc[0]) if "geo_name" in sub and not sub.empty else names.get(geo_id, ""),
                "state_code": str(sub["state_code"].iloc[0]) if "state_code" in sub and not sub.empty else meta.get("state_code", ""),
                "source": meta.get("source", ""), "product": meta.get("product", ""),
                "version": meta.get("version", ""), "run_time_utc": meta.get("run_time_utc", pd.NaT),
                "expected_hours": expected_hours, "observed_hours": observed,
                "missing_hours": missing_hours, "coverage_fraction": coverage,
                "agg_method": agg, "status": status, "issues": issues,
            })

    report = pd.DataFrame(rows, columns=list(VALIDATION_COLUMNS))
    if not report.empty:
        report["run_time_utc"] = pd.to_datetime(report["run_time_utc"], utc=True)
    summary = {
        "geo_level": geo_level,
        "expected_geographies": len(expected_ids),
        "observed_geographies": len(expected_set & observed_ids),
        "missing_geographies": sorted(expected_set - observed_ids),
        "unexpected_geographies": sorted(observed_ids - expected_set),
        "error_rows": int((report["status"] == "error").sum()) if not report.empty else len(expected_ids),
        "warning_rows": int((report["status"] == "warning").sum()) if not report.empty else 0,
        "ok": bool(not report.empty and (report["status"] != "error").all()),
    }
    return report, summary
