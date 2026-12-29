"""Daily Garmin tables: cleaning, wear quality control, personal anomalies and the behaviour feature columns."""
from __future__ import annotations

import numpy as np
import pandas as pd

GARMIN_COLUMNS = {"participant_id": "participant_id", "calendardate": "date",
                  "restingheartrateinbeatsperminute": "rhr", "steps": "steps",
                  "averagestresslevel": "stress", "sleepdurationinseconds": "sleep_seconds"}


def clean_garmin(frame: pd.DataFrame) -> pd.DataFrame:
    """Minimal daily table: non-positive RHR/sleep and negative steps/stress are unknown, not zero or normal."""
    result = frame.rename(columns=GARMIN_COLUMNS)[["participant_id", "date", "rhr", "steps", "stress", "sleep_seconds"]]
    result = result.assign(date=pd.to_datetime(result["date"]).dt.normalize())
    if result[["participant_id", "date"]].isna().any().any() or result.duplicated(["participant_id", "date"]).any():
        raise ValueError("Nonunique or missing participant-date keys")
    for column in ("rhr", "steps", "stress", "sleep_seconds"):
        result[column] = pd.to_numeric(result[column], errors="coerce")
    result["rhr"] = result["rhr"].where(np.isfinite(result["rhr"]) & (result["rhr"] > 0))
    result["steps"] = result["steps"].where(np.isfinite(result["steps"]) & (result["steps"] >= 0))
    result["stress"] = result["stress"].where(np.isfinite(result["stress"]) & (result["stress"] >= 0))
    sleep = result["sleep_seconds"].where(np.isfinite(result["sleep_seconds"]) & (result["sleep_seconds"] > 0))
    result["sleep_hours"] = sleep / 3600.0
    return result.drop(columns="sleep_seconds").sort_values(["participant_id", "date"]).reset_index(drop=True)


def apply_wear_qc(frame: pd.DataFrame, steps_column: str = "steps") -> pd.DataFrame:
    """Treat RHR as unknown on person-days without a wear proxy (steps finite and > 0).

    Returns a copy; the RHR of excluded days becomes NaN, so it is never used as a baseline value or
    mistaken for a normal day.
    """
    result = frame.copy()
    steps = pd.to_numeric(result[steps_column], errors="coerce")
    worn = np.isfinite(steps) & (steps > 0)
    result["rhr"] = pd.to_numeric(result["rhr"], errors="coerce").where(worn)
    return result


BEHAVIOR_VARIABLES = ("steps", "sleep_hours", "stress")


def season_day(dates: pd.Series | pd.DatetimeIndex) -> np.ndarray:
    """Day of a leap-year calendar, so 29 Feb is distinct and year boundaries are circular."""
    index = pd.DatetimeIndex(dates)
    frame = pd.DataFrame({"year": 2000, "month": index.month, "day": index.day})
    return pd.DatetimeIndex(pd.to_datetime(frame)).day_of_year.to_numpy()


def personal_anomalies(garmin: pd.DataFrame, train_end: pd.Timestamp, window: int = 60,
                       min_periods: int = 40) -> tuple[pd.DataFrame, dict]:
    """Behavior anomalies ``(x - personal prior-``window``-day median) / s_v`` (needing ``min_periods`` of those days);
    ``s_v`` is the train IQR of those deviations. The defaults (60, 40) are the research's."""
    pieces = []
    for participant, group in garmin.groupby("participant_id", sort=True):
        series = group.assign(date=pd.to_datetime(group["date"]).dt.normalize()).set_index("date").sort_index()
        calendar = pd.date_range(series.index.min(), series.index.max(), freq="D")
        frame = pd.DataFrame(index=calendar)
        for variable in BEHAVIOR_VARIABLES:
            values = pd.to_numeric(series[variable], errors="coerce").reindex(calendar)
            baseline = values.shift(1).rolling(window, min_periods=min_periods).median()
            frame[variable] = values - baseline
        frame.insert(0, "participant_id", participant)
        frame.index.name = "date"
        pieces.append(frame.reset_index())
    deviations = pd.concat(pieces, ignore_index=True)
    train = deviations[deviations["date"] <= train_end]
    scales = {}
    for variable in BEHAVIOR_VARIABLES:
        values = train[variable].to_numpy(dtype=float)
        values = values[np.isfinite(values)]
        q1, q3 = np.percentile(values, [25, 75]) if values.size > 1 else (0.0, 0.0)
        scales[variable] = float(q3 - q1) if q3 > q1 else None
    for variable, scale in scales.items():
        if scale is None:
            deviations = deviations.drop(columns=variable)
        else:
            deviations[variable] = deviations[variable] / scale
    return deviations, scales


V1_COLUMNS = ["participant_id", "date", "rhr", "steps", "stress", "sleep_hours"]
LOCAL_UTC_OFFSET_SECONDS = 8 * 3600                     # Asia/Taipei, no daylight saving
RAW_TO_NEW = {
    "minheartrateinbeatsperminute": "hr_min", "maxheartrateinbeatsperminute": "hr_max",
    "averageheartrateinbeatsperminute": "hr_avg", "distanceinmeters": "distance_m", "floorsclimbed": "floors",
    "maxstresslevel": "stress_max", "stressdurationinseconds": "stress_total_h",
    "reststressdurationinseconds": "rest_stress_h", "activitystressdurationinseconds": "activity_stress_h",
    "lowstressdurationinseconds": "low_stress_h", "mediumstressdurationinseconds": "medium_stress_h",
    "highstressdurationinseconds": "high_stress_h", "deepsleepdurationinseconds": "sleep_deep_h",
    "lightsleepdurationinseconds": "sleep_light_h", "remsleepinseconds": "sleep_rem_h",
    "awakedurationinseconds": "sleep_awake_h", "unmeasurablesleepinseconds": "sleep_unmeasurable_h",
    "starttimeinseconds": "sleep_start_hour"}
HEART_RATE = ("hr_min", "hr_max", "hr_avg")
COUNTS = ("distance_m", "floors", "stress_max")
SLEEP_DURATIONS = ("sleep_deep_h", "sleep_light_h", "sleep_rem_h", "sleep_awake_h", "sleep_unmeasurable_h")
STRESS_DURATIONS = ("stress_total_h", "rest_stress_h", "activity_stress_h", "low_stress_h", "medium_stress_h",
                    "high_stress_h")
NEW_COLUMNS = [*HEART_RATE, *COUNTS, *STRESS_DURATIONS, *SLEEP_DURATIONS, "sleep_start_hour"]
RAW_COLUMNS = ["participant_id", "calendardate", *RAW_TO_NEW, "restingheartrateinbeatsperminute", "steps",
               "averagestresslevel", "sleepdurationinseconds"]
GP_VARIABLES = ("hr_min", "hr_max", "hr_avg", "distance_m", "floors", "stress_max", "high_stress_h", "rest_stress_h",
                "sleep_deep_h", "sleep_rem_h", "sleep_awake_h", "sleep_start_hour")


def sleep_start_hour(epoch_seconds: pd.Series) -> pd.Series:
    """Local (UTC+8) clock hour of sleep start on a 12-36 scale (00:30 -> 24.5), so bedtimes never wrap at midnight.

    ``starttimeinseconds`` is a Unix epoch in UTC (aggregate check: the median local clock time is about 23:20).
    """
    seconds = pd.to_numeric(epoch_seconds, errors="coerce")
    seconds = seconds.where(np.isfinite(seconds) & (seconds > 0))
    local = (seconds + LOCAL_UTC_OFFSET_SECONDS) % 86400 / 3600.0
    return (local - 12.0) % 24.0 + 12.0


def clean_garmin_v2(frame: pd.DataFrame) -> pd.DataFrame:
    """v1 columns (from ``clean_garmin``) followed by the new cleaned columns, one row per participant-date."""
    base = clean_garmin(frame)
    raw = frame.rename(columns={"calendardate": "date"})[["participant_id", "date", *RAW_TO_NEW]]
    raw = raw.assign(date=pd.to_datetime(raw["date"]).dt.normalize()).rename(columns=RAW_TO_NEW)
    for column in NEW_COLUMNS:
        if column != "sleep_start_hour":
            raw[column] = pd.to_numeric(raw[column], errors="coerce")
    for column in HEART_RATE:
        raw[column] = raw[column].where(np.isfinite(raw[column]) & (raw[column] > 0))
    for column in (*COUNTS, *STRESS_DURATIONS, *SLEEP_DURATIONS):
        raw[column] = raw[column].where(np.isfinite(raw[column]) & (raw[column] >= 0))
    for column in (*STRESS_DURATIONS, *SLEEP_DURATIONS):
        raw[column] = raw[column] / 3600.0
    raw["sleep_start_hour"] = sleep_start_hour(raw["sleep_start_hour"])
    merged = base.merge(raw, on=["participant_id", "date"], how="left", validate="one_to_one")
    no_sleep = merged["sleep_hours"].isna()
    merged.loc[no_sleep, [*SLEEP_DURATIONS, "sleep_start_hour"]] = np.nan
    return merged[[*V1_COLUMNS, *NEW_COLUMNS]]


def personal_anomalies_for(garmin: pd.DataFrame, train_end: pd.Timestamp, variables) -> tuple[pd.DataFrame, dict]:
    """``personal_anomalies`` for an arbitrary variable list (same arithmetic).

    ``(x - personal prior-60-day median) / s_v`` with ``s_v`` the train IQR of those deviations; zero IQR drops the
    variable.
    """
    pieces = []
    for participant, group in garmin.groupby("participant_id", sort=True):
        series = group.assign(date=pd.to_datetime(group["date"]).dt.normalize()).set_index("date").sort_index()
        calendar = pd.date_range(series.index.min(), series.index.max(), freq="D")
        frame = pd.DataFrame(index=calendar)
        for variable in variables:
            values = pd.to_numeric(series[variable], errors="coerce").reindex(calendar)
            baseline = values.shift(1).rolling(60, min_periods=40).median()
            frame[variable] = values - baseline
        frame.insert(0, "participant_id", participant)
        frame.index.name = "date"
        pieces.append(frame.reset_index())
    deviations = pd.concat(pieces, ignore_index=True)
    train = deviations[deviations["date"] <= train_end]
    scales = {}
    for variable in variables:
        values = train[variable].to_numpy(dtype=float)
        values = values[np.isfinite(values)]
        q1, q3 = np.percentile(values, [25, 75]) if values.size > 1 else (0.0, 0.0)
        scales[variable] = float(q3 - q1) if q3 > q1 else None
    for variable, scale in scales.items():
        if scale is None:
            deviations = deviations.drop(columns=variable)
        else:
            deviations[variable] = deviations[variable] / scale
    return deviations, scales


def extra_behavior_features(garmin_v2: pd.DataFrame, train_end: pd.Timestamp) -> tuple[pd.DataFrame, dict]:
    """Family ``Gp``: ``gp_<variable>`` (value at t) and ``gp_<variable>_3d`` (mean of t-2..t, at least 2 days)."""
    deviations, scales = personal_anomalies_for(garmin_v2, train_end, GP_VARIABLES)
    pieces = []
    for participant, group in deviations.groupby("participant_id", sort=True):
        group = group.set_index("date").sort_index()
        columns = {}
        for variable in [c for c in group.columns if c != "participant_id"]:
            columns[f"gp_{variable}"] = group[variable]
            columns[f"gp_{variable}_3d"] = group[variable].rolling(3, min_periods=2).mean()
        frame = pd.DataFrame(columns, index=group.index)
        frame.insert(0, "participant_id", participant)
        pieces.append(frame.reset_index())
    return pd.concat(pieces, ignore_index=True), scales
