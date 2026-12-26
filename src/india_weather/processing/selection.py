"""Deterministic selection views over overlapping/revised data.

- ``forecast_latest_as_of``: per geography/valid hour, the forecast row with
  the greatest ``run_time_utc <= as_of_utc`` (backtest-safe "what was known").
- ``select_reanalysis_best``: per geography/valid hour, prefer ``era5_final``
  over ``era5t`` (then latest ``ingested_at_utc``).

All source rows are retained in Gold tables; these functions only *select*.
"""

from __future__ import annotations

from typing import Any

import pandas as pd

from india_weather.utils.exceptions import ProcessingError
from india_weather.utils.logging import get_logger

log = get_logger(__name__)

_BASE_KEYS = ("geo_type", "geo_id", "valid_time_utc", "source")


def _keys(df: pd.DataFrame, extra: str) -> list[str]:
    keys = [c for c in _BASE_KEYS if c in df.columns]
    if extra not in keys and extra in df.columns:
        keys.append(extra)
    return keys


def select_forecast_latest_as_of(rows: Any, *, as_of_utc: str, strategy: str = "latest_as_of",
                                 fixed_lead_hours: float | None = None) -> pd.DataFrame:
    """Pick the latest forecast run per valid hour with run_time <= as_of."""
    if not isinstance(rows, pd.DataFrame) or rows.empty:
        raise ProcessingError("select_forecast_latest_as_of requires a non-empty DataFrame")
    for col in ("valid_time_utc", "run_time_utc"):
        if col not in rows.columns:
            raise ProcessingError(f"Forecast rows lack {col!r}")
    df = rows.copy()
    df["run_time_utc"] = pd.to_datetime(df["run_time_utc"], utc=True)
    df["valid_time_utc"] = pd.to_datetime(df["valid_time_utc"], utc=True)
    as_of = pd.Timestamp(as_of_utc).tz_convert("UTC") if pd.Timestamp(as_of_utc).tzinfo else pd.Timestamp(as_of_utc).tz_localize("UTC")
    df = df[df["run_time_utc"] <= as_of]
    if df.empty:
        return df
    if strategy == "fixed_lead":
        if fixed_lead_hours is None:
            raise ProcessingError("fixed_lead strategy requires fixed_lead_hours")
        lead = (df["valid_time_utc"] - df["run_time_utc"]).dt.total_seconds() / 3600.0
        df = df[(lead >= float(fixed_lead_hours)) & (lead < float(fixed_lead_hours) + 24)]
        if df.empty:
            return df
        df = df.assign(_lead=lead.loc[df.index]).sort_values(
            ["_lead"] + [c for c in ("ingested_at_utc",) if c in df.columns]
        ).drop(columns=["_lead"])
        return df.drop_duplicates(subset=_keys(df, ""), keep="first").reset_index(drop=True)
    if strategy != "latest_as_of":
        raise ProcessingError(f"Unknown forecast selection strategy: {strategy!r}")
    sort_cols = _keys(df, "run_time_utc") + [c for c in ("ingested_at_utc",) if c in df.columns]
    df = df.sort_values(sort_cols)
    return df.drop_duplicates(subset=_keys(df, ""), keep="last").reset_index(drop=True)


def select_reanalysis_best(rows: Any, *, prefer: str = "era5_final") -> pd.DataFrame:
    """Pick the preferred reanalysis version per valid hour (final over ERA5T)."""
    if not isinstance(rows, pd.DataFrame) or rows.empty:
        raise ProcessingError("select_reanalysis_best requires a non-empty DataFrame")
    if "version" not in rows.columns:
        raise ProcessingError("Reanalysis rows lack 'version'")
    df = rows.copy()
    rank = {prefer: 2, "era5t": 1}
    df["_pref"] = df["version"].map(lambda v: rank.get(str(v), 0))
    # Preference outranks ingestion time: era5_final wins even if an era5t
    # row was ingested later. Sort by group keys, then preference, then time
    # (never by the version string itself, which would order era5t last).
    sort_cols = _keys(df, "") + ["_pref"]
    if "ingested_at_utc" in df.columns:
        df["ingested_at_utc"] = pd.to_datetime(df["ingested_at_utc"], utc=True)
        sort_cols.append("ingested_at_utc")
    df = df.sort_values(sort_cols)
    subset = [c for c in _BASE_KEYS if c in df.columns]
    return df.drop_duplicates(subset=subset, keep="last").drop(columns=["_pref"]).reset_index(drop=True)
