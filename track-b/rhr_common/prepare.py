"""Build the v2 inputs from the raw sources, check them against v1, and compute the counts-only gate and audit."""
from __future__ import annotations

import os
from pathlib import Path

import numpy as np
import pandas as pd

from rhr_common.air import AIR_YEARS, LONG_COLUMNS, V1_CHANNELS, build_air_v2, select_rows
from rhr_common.garmin import RAW_COLUMNS, clean_garmin_v2
from rhr_common.panels import (
    CALENDAR_PATH,
    Inputs,
    assert_wave5_equal,
    build_panel,
    extended_panel,
    families,
    fit_info,
    load_calendar,
    load_inputs,
)
from rhr_common.static import SOURCE_COLUMNS, assert_export_schema, build_static

TRACK_B = Path(__file__).resolve().parent.parent
GARMIN_V1 = TRACK_B / "rhr_inputs_v2/.private/inputs/v1/garmin_daily.csv"
AIR_V1 = TRACK_B / "rhr_inputs_v2/.private/inputs/v1/air_daily.csv"
GARMIN_SOURCE = "IOT/2020_Garmin_elder/Garmin_2020_2024_combined.csv"
WIDE_SOURCE = "IOT/2020_Garmin_elder/2020_Garmin.csv"
AIR_DIR = "IOT/01_SHARED_DATA/AirPollution_Taiwan/daily_long_with_station_geo"
AIR_TOLERANCE = 1e-9
MIN_CELL = 10

# Wave 6 test counts (K -> at-risk origins, onsets) that the canonical keys must reproduce.
REFERENCE_TEST_COUNTS = {3: (14782, 1762), 5: (16429, 660)}


class V1Mismatch(AssertionError):
    """The v2 table does not reproduce the v1 table on its overlap."""


def compare_to_v1(v1: pd.DataFrame, v2: pd.DataFrame, keys: list[str], columns: list[str], tolerance: float,
                  *, same_rows: bool) -> dict:
    """Counts of key and value differences between a v1 table and the matching v2 columns.

    ``max_abs_diff`` is over cells finite in both; a cell finite in only one table is a mismatch. Raises ``V1Mismatch``
    on any key or value mismatch (rows only in v2 are allowed unless ``same_rows``).
    """
    left = v1[[*keys, *columns]]
    right = v2[[*keys, *columns]]
    merged = left.merge(right, on=keys, how="outer", suffixes=("_v1", "_v2"), indicator=True)
    only_v1 = int((merged["_merge"] == "left_only").sum())
    only_v2 = int((merged["_merge"] == "right_only").sum())
    both = merged[merged["_merge"] == "both"]
    mismatches, worst = 0, 0.0
    for column in columns:
        first = pd.to_numeric(both[f"{column}_v1"], errors="coerce").to_numpy(dtype=float)
        second = pd.to_numeric(both[f"{column}_v2"], errors="coerce").to_numpy(dtype=float)
        finite = np.isfinite(first) & np.isfinite(second)
        mismatches += int((np.isfinite(first) != np.isfinite(second)).sum())
        if finite.any():
            gap = np.abs(first[finite] - second[finite])
            mismatches += int((gap > tolerance).sum())
            worst = max(worst, float(gap.max()))
    report = {"rows_v1": int(len(v1)), "rows_v2": int(len(v2)), "rows_only_in_v1": only_v1, "rows_only_in_v2": only_v2,
              "cells_compared": int(len(both) * len(columns)), "cell_mismatches": mismatches, "max_abs_diff": worst,
              "tolerance": tolerance}
    if only_v1 or mismatches or (same_rows and only_v2):
        raise V1Mismatch(f"v1 equality failed: {report}")
    return report


def read_v1_tables(garmin_path: Path = GARMIN_V1, air_path: Path = AIR_V1) -> tuple[pd.DataFrame, pd.DataFrame]:
    garmin = pd.read_csv(garmin_path, dtype={"participant_id": str}, parse_dates=["date"], float_precision="round_trip")
    air = pd.read_csv(air_path, dtype={"station": str}, parse_dates=["date"], float_precision="round_trip")
    return garmin, air


def v1_equality(garmin_v2_table: pd.DataFrame, air_v2_table: pd.DataFrame, garmin_v1: pd.DataFrame,
                air_v1: pd.DataFrame) -> dict:
    return {"garmin": compare_to_v1(garmin_v1, garmin_v2_table, ["participant_id", "date"],
                                    ["rhr", "steps", "stress", "sleep_hours"], 0.0, same_rows=True),
            "air": compare_to_v1(air_v1, air_v2_table, ["station", "date"],
                                 [*V1_CHANNELS, "location_changed"], AIR_TOLERANCE, same_rows=False)}


def read_sources(project: Path, mapping_path: Path) -> dict:
    """Raw frames from ``IOT/``; the wide table is read with the whitelisted columns only."""
    mapping = pd.read_csv(mapping_path, dtype={"participant_id": str, "station": str}, parse_dates=["date"])
    garmin = pd.read_csv(project / GARMIN_SOURCE, usecols=RAW_COLUMNS, dtype={"participant_id": str})
    wide = pd.read_csv(project / WIDE_SOURCE, usecols=SOURCE_COLUMNS, dtype=str)
    stations = set(mapping["station"].dropna())
    parts = []
    for year in AIR_YEARS:
        part = pd.read_parquet(project / AIR_DIR / f"daily_long_{year}_geo.parquet", columns=LONG_COLUMNS)
        parts.append(select_rows(part, stations))
    return {"mapping": mapping, "garmin_raw": garmin, "wide": wide, "air_parts": parts, "stations": stations}


def build_inputs(sources: dict, calendar_path: Path = CALENDAR_PATH) -> tuple[Inputs, dict]:
    """Inputs plus the preparation counts (linkage, cleaning) collected on the way."""
    garmin = clean_garmin_v2(sources["garmin_raw"])
    air = build_air_v2(sources["air_parts"], sources["stations"])
    static, linkage = build_static(sources["wide"], set(garmin["participant_id"]))
    assert_export_schema(static)
    inputs = Inputs(garmin, air, static, load_calendar(calendar_path), sources["mapping"])
    return inputs, {"linkage": linkage, "air": dict(air.attrs)}


# --------------------------------------------------------------- audits
def _rate(frame: pd.DataFrame, columns) -> dict:
    return {c: round(float(frame[c].isna().mean()), 6) for c in columns}


def table_audit(inputs: Inputs) -> dict:
    garmin, air = inputs.garmin_v2, inputs.air_v2
    new = [c for c in garmin.columns if c not in ("participant_id", "date")]
    return {
        "garmin": {"rows": int(len(garmin)), "persons": int(garmin["participant_id"].nunique()),
                   "date_start": str(garmin["date"].min().date()), "date_end": str(garmin["date"].max().date()),
                   "missing_rate": _rate(garmin, new),
                   "sleep_start_hour_quantiles_5_50_95": [round(float(v), 3) for v in
                                                          garmin["sleep_start_hour"].quantile([.05, .5, .95])]},
        "air": {"rows": int(len(air)), "stations": int(air["station"].nunique()),
                "date_start": str(air["date"].min().date()), "date_end": str(air["date"].max().date()),
                "missing_rate": _rate(air, [c for c in air.columns if c not in ("station", "date")]),
                "valid_days": {c: int(air[c].notna().sum()) for c in air.columns if c not in ("station", "date")}},
        "static": {"rows": int(len(inputs.static)), "columns": list(inputs.static.columns[1:])},
        "calendar": {"range": inputs.calendar["range"], "off_days": len(inputs.calendar["off_days"]),
                     "holidays": len(inputs.calendar["holidays"]),
                     "makeup_workdays": len(inputs.calendar["makeup_workdays"]),
                     "lny_days": len(inputs.calendar["lny_days"]),
                     "typhoon_available": bool(inputs.calendar["typhoon"]["available"]),
                     "typhoon_days": len(inputs.calendar["typhoon"].get("dates", []))}}


def _withhold(count: int):
    return count if count >= MIN_CELL else f"<{MIN_CELL}"


def family_counts(panel: pd.DataFrame, family_columns: dict) -> dict:
    """Per family and split: column count, mean per-column missing rate, share of rows with every column present."""
    result = {}
    for name, columns in family_columns.items():
        if not columns:
            result[name] = {"columns": 0}
            continue
        entry = {"columns": len(columns)}
        for split in ("train", "validation", "test"):
            part = panel.loc[panel["split"] == split, columns]
            entry[split] = {"mean_missing_rate": round(float(part.isna().to_numpy().mean()), 5),
                            "complete_row_share": round(float(part.notna().all(axis=1).mean()), 5),
                            "all_missing_columns": int(part.isna().all().sum())}
        result[name] = entry
    return result


def key_counts(panel: pd.DataFrame) -> dict:
    """Test-split at-risk / onset counts per K against the Wave 6 reference (``match`` is the gate verdict)."""
    test = panel[panel["split"] == "test"]
    result = {}
    for k, expected in REFERENCE_TEST_COUNTS.items():
        at_risk = test["dev0"].notna() & (test["dev0"] < k)
        onsets = at_risk & (test["delta"] >= k)
        observed = (int(at_risk.sum()), int(onsets.sum()))
        result[f"K{k}"] = {"at_risk": observed[0], "onsets": observed[1], "reference": list(expected),
                           "match": observed == expected}
    return result


def gate_counts(inputs: Inputs, linkage: dict | None = None) -> tuple[dict, pd.DataFrame]:
    """Counts-only gate: Wave 5 equality, key counts, family missingness, persons per split, static coverage."""
    panel = extended_panel(inputs)
    assert_wave5_equal(panel, inputs)
    fams = families(panel)
    persons = {s: int(panel.loc[panel["split"] == s, "participant_id"].nunique()) for s in
               ("train", "validation", "test")}
    rows = {s: int((panel["split"] == s).sum()) for s in ("train", "validation", "test")}
    panel_persons = set(panel["participant_id"])
    static = inputs.static[inputs.static["participant_id"].isin(panel_persons)]
    coverage = {c: _withhold(int(static[c].notna().sum())) for c in static.columns[1:]}
    info = fit_info(inputs)
    report = {"wave5_equality": "passed", "rows": rows, "persons": persons, "key_counts": key_counts(panel),
              "families": family_counts(panel, fams), "static_persons_with_value": coverage,
              "panel_persons_without_static": int(len(panel_persons - set(static["participant_id"]))),
              "gp_variables_removed_zero_iqr": [v for v, s in info["gp_scales"].items() if s is None],
              "env_channels_kept": info["env_channels_kept"],
              "env_channels_removed_zero_iqr": [c for c, s in info["env_scales"].items() if s is None],
              "env_heat_cold_threshold_defined": info["env_thresholds"]["heat"] is not None,
              "panel_rows_without_label": int(len(extended_panel(inputs, require_label=False)) - len(panel))}
    if linkage is not None:
        report["linkage"] = linkage
    return report, panel


def write_csv_exclusive(frame: pd.DataFrame, path: Path) -> None:
    """Write ``frame`` to a new 0600 file; never overwrite."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", newline="") as stream:
        frame.to_csv(stream, index=False)


def wave5_reference_equal(inputs_dir: Path, mapping_path: Path, garmin_v1: Path = GARMIN_V1, air_v1: Path = AIR_V1) -> dict:
    """Reload the written v2 files and compare the extended panel with Wave 5 ``build_panel`` on the v1 files."""
    inputs = load_inputs(inputs_dir, mapping_path)
    garmin = pd.read_csv(garmin_v1, dtype={"participant_id": str}, parse_dates=["date"])
    air = pd.read_csv(air_v1, dtype={"station": str}, parse_dates=["date"])
    reference = build_panel(garmin, inputs.mapping, air)
    panel = extended_panel(inputs)
    if not panel[["participant_id", "date"]].equals(reference[["participant_id", "date"]]):
        raise AssertionError("Extended panel keys differ from the Wave 5 panel")
    pd.testing.assert_frame_equal(panel[list(reference.columns)], reference, check_exact=False, rtol=1e-12, atol=1e-12)
    return {"rows": int(len(reference)), "columns_compared": len(reference.columns), "keys_equal": True}
