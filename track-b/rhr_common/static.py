"""Questionnaire covariates (family Z)."""
from __future__ import annotations

import numpy as np
import pandas as pd

ID_COLUMNS = ("ID", "IDx", "IDxx", "IDu", "IDuu")
STATIC_COLUMNS = {
    "sex": "sex", "age": "age", "ageg": "ageg", "bmi": "bmi", "bmig": "bmig", "htn": "htn", "dm": "dm",
    "heartdz": "heartdz", "pasetotalscore": "pase_total", "pasetotalscoreg": "pase_group",
    "Number of adaptive behaviors": "n_adaptive", "經常在意天氣": "weather_care",
    "A3.　針對非常炎熱天氣對健康狀況的影響評分": "heat_score",
    "A4_15.　吹冷氣(包括自家與公共場所)": "use_aircon",
    "A4_05.　天氣炎熱自我適應方法_待在室內或家裡": "stay_home"}
BINARY = ("sex", "ageg", "bmig", "htn", "dm", "heartdz", "pase_group", "weather_care", "use_aircon", "stay_home")
SOURCE_COLUMNS = [*ID_COLUMNS, *STATIC_COLUMNS]


def _person_value(values: pd.Series) -> float:
    """Per-person mode of the non-null values (smallest on ties); NaN if none."""
    values = values.dropna()
    if values.empty:
        return float("nan")
    return float(values.mode().sort_values().iloc[0])


def build_static(wide: pd.DataFrame, participant_ids) -> tuple[pd.DataFrame, dict]:
    """``(static table keyed by participant_id, linkage/variation counts)``.

    The person key of a row is the first non-null of ``ID, IDx, IDxx, IDu, IDuu``; rows whose non-null keys disagree
    are counted (``ambiguous_rows``) and dropped. Persons are linked to Garmin ``participant_id`` by exact string match.
    Values are the per-person mode; persons whose value varies across rows are counted per column.
    """
    selected = wide[list(SOURCE_COLUMNS)]                # KeyError if absent; nothing else is touched
    ids = selected[list(ID_COLUMNS)].astype("string").apply(lambda column: column.str.strip())
    key = ids.bfill(axis=1).iloc[:, 0]
    distinct = ids.nunique(axis=1)
    ambiguous = distinct > 1
    frame = selected[list(STATIC_COLUMNS)].rename(columns=STATIC_COLUMNS)
    non_numeric = {}
    for column in frame.columns:
        converted = pd.to_numeric(frame[column], errors="coerce")
        non_numeric[column] = int((converted.isna() & frame[column].notna()).sum())
        frame[column] = converted
    frame.insert(0, "participant_id", key.astype(object))
    usable = frame[key.notna() & ~ambiguous]
    wanted = set(participant_ids)
    matched_ids = set(usable["participant_id"]) & wanted
    usable = usable[usable["participant_id"].isin(matched_ids)]
    grouped = usable.groupby("participant_id", sort=True)
    static = grouped[list(frame.columns[1:])].agg(_person_value).reset_index()
    varying = {column: int((grouped[column].nunique() > 1).sum()) for column in frame.columns[1:]}
    bad_binary = {column: int((~static[column].dropna().isin([0.0, 1.0])).sum()) for column in BINARY}
    counts = {"wide_rows": int(len(wide)), "rows_without_id": int(key.isna().sum()),
              "ambiguous_rows": int(ambiguous.sum()), "wide_persons": int(key.dropna().nunique()),
              "garmin_persons": len(wanted), "matched": len(matched_ids),
              "unmatched_static_persons": int(key.dropna().nunique() - len(set(key.dropna()) & wanted)),
              "garmin_without_static": len(wanted - matched_ids),
              "persons_varying_by_column": varying, "non_numeric_values_by_column": non_numeric,
              "binary_values_outside_0_1_by_column": bad_binary,
              "persons_with_value_by_column": {c: int(static[c].notna().sum()) for c in frame.columns[1:]}}
    return static, counts


def encoded_columns() -> list[str]:
    return ["participant_id", *STATIC_COLUMNS.values()]


def assert_export_schema(static: pd.DataFrame) -> None:
    """Guard used in tests and ``prepare``: the export holds exactly the whitelist, all numeric, and no text."""
    if list(static.columns) != encoded_columns():
        raise ValueError("Static export columns differ from the whitelist")
    for column in static.columns[1:]:
        if not np.issubdtype(static[column].dtype, np.number):
            raise ValueError("Static export holds a non-numeric column")
