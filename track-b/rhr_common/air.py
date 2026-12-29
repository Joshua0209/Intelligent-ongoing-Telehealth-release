"""Station air-quality series: climatology, anomalies, exposure windows, the participant-station link and the v2 daily table."""
from __future__ import annotations

import math

import numpy as np
import pandas as pd

from rhr_common.garmin import season_day


def calendar_dates(values: pd.Series) -> pd.Series:
    result = pd.to_datetime(values, errors="raise")
    if getattr(result.dt, "tz", None) is not None:
        result = result.dt.tz_convert("Asia/Taipei").dt.tz_localize(None)
    return result.dt.normalize()


CHANNELS = ("temperature", "pm25", "no2", "co")

BASE_YEARS = (2014, 2019)
HALF_WINDOW = 15
MIN_CLIMATOLOGY_VALUES = 60
COVERAGE = 0.8
PAST_WINDOWS = {"w1_2": (1, 2), "w1_7": (1, 7), "w1_14": (1, 14), "w1_30": (1, 30), "w1_50": (1, 50)}
LEAD_WINDOWS = {"lead7": 7, "lead30": 30}
LAG_BLOCKS = {"b1": (1, 1), "b2_3": (2, 3), "b4_7": (4, 7), "b8_14": (8, 14), "b15_30": (15, 30), "b31_50": (31, 50)}
RAW_WINDOWS = {"raw0_1": (0, 1), "raw0_7": (0, 7), "raw0_50": (0, 50)}


def circular_distance(first, second):
    gap = np.abs(np.asarray(first) - np.asarray(second))
    return np.minimum(gap, 366 - gap)


def station_series(air: pd.DataFrame) -> dict:
    """Calendar-complete channel frames per station (index = date)."""
    if air.duplicated(["station", "date"]).any():
        raise ValueError("Duplicate station-date rows")
    result = {}
    for station, group in air.groupby("station", sort=True):
        frame = group.assign(date=pd.to_datetime(group["date"]).dt.normalize()).set_index("date").sort_index()
        calendar = pd.date_range(frame.index.min(), frame.index.max(), freq="D")
        result[station] = frame[[c for c in CHANNELS if c in frame.columns]].reindex(calendar)
        result[station].index.name = "date"
    return result


def climatology(series: dict, base_years=BASE_YEARS) -> dict:
    """``{(station, channel): array of length 367}`` indexed by leap-calendar day of year (NaN if < 60 values)."""
    table = {}
    for station, frame in series.items():
        in_base = (frame.index.year >= base_years[0]) & (frame.index.year <= base_years[1])
        base = frame[in_base]
        doys = season_day(base.index)
        for channel in frame.columns:
            values = base[channel].to_numpy(dtype=float)
            ok = np.isfinite(values)
            result = np.full(367, np.nan)
            for day in range(1, 367):
                chosen = values[ok & (circular_distance(doys, day) <= HALF_WINDOW)]
                if chosen.size >= MIN_CLIMATOLOGY_VALUES:
                    result[day] = np.median(chosen)
            table[(station, channel)] = result
    return table


def anomalies(series: dict, clim: dict, base_years=BASE_YEARS) -> tuple[dict, dict]:
    """Per-station anomaly frames and the pooled base-year deviation IQR ``s_c`` (None for zero IQR)."""
    deviations = {}
    for station, frame in series.items():
        doys = season_day(frame.index)
        deviation = pd.DataFrame(index=frame.index)
        for channel in frame.columns:
            deviation[channel] = frame[channel].to_numpy(dtype=float) - clim[(station, channel)][doys]
        deviations[station] = deviation
    scales = {}
    for channel in CHANNELS:
        pooled = []
        for deviation in deviations.values():
            if channel in deviation.columns:
                mask = (deviation.index.year >= base_years[0]) & (deviation.index.year <= base_years[1])
                values = deviation.loc[mask, channel].to_numpy(dtype=float)
                pooled.append(values[np.isfinite(values)])
        values = np.concatenate(pooled) if pooled else np.empty(0)
        if values.size < 2:
            scales[channel] = None
            continue
        q1, q3 = np.percentile(values, [25, 75])
        scales[channel] = float(q3 - q1) if q3 > q1 else None
    result = {}
    for station, deviation in deviations.items():
        frame = pd.DataFrame(index=deviation.index)
        for channel, scale in scales.items():
            if scale is not None and channel in deviation.columns:
                frame[channel] = deviation[channel] / scale
        result[station] = frame
    return result, scales


def past_mean(series: pd.Series, first: int, last: int, coverage: float = COVERAGE) -> pd.Series:
    """Mean of days ``t-last .. t-first`` (``first >= 0``); needs ``coverage`` of the days valid."""
    length = last - first + 1
    return series.shift(first).rolling(length, min_periods=math.ceil(coverage * length)).mean()


def lead_mean(series: pd.Series, length: int, coverage: float = COVERAGE) -> pd.Series:
    """Mean of days ``t+1 .. t+length`` (future exposure, used only as a negative control)."""
    return series.rolling(length, min_periods=math.ceil(coverage * length)).mean().shift(-length)


def exposure_table(series: dict, anomaly_frames: dict) -> pd.DataFrame:
    """Station-date table of every window exposure, keyed by ``station`` and ``date``.

    Columns are ``<channel>__<window>``: past anomaly windows, lead windows, lag blocks and raw-concentration windows.
    """
    pieces = []
    for station, frame in anomaly_frames.items():
        columns = {}
        for channel in frame.columns:
            s = frame[channel]
            for name, (first, last) in PAST_WINDOWS.items():
                columns[f"{channel}__{name}"] = past_mean(s, first, last)
            for name, length in LEAD_WINDOWS.items():
                columns[f"{channel}__{name}"] = lead_mean(s, length)
            for name, (first, last) in LAG_BLOCKS.items():
                columns[f"{channel}__{name}"] = past_mean(s, first, last)
        for channel in series[station].columns:
            raw = series[station][channel]
            for name, (first, last) in RAW_WINDOWS.items():
                columns[f"{channel}__{name}"] = past_mean(raw, first, last)
            columns[f"{channel}__rawsame1_7"] = past_mean(raw, 1, 7)
            columns[f"{channel}__rawsame1_30"] = past_mean(raw, 1, 30)
        table = pd.DataFrame(columns, index=series[station].index)
        table.insert(0, "station", station)
        pieces.append(table.reset_index())
    return pd.concat(pieces, ignore_index=True)


def single_station_persons(mapping: pd.DataFrame) -> tuple[pd.Series, int]:
    """Person -> station for people mapped to exactly one station; also the number of excluded people."""
    counts = mapping.groupby("participant_id")["station"].nunique()
    kept = counts[counts == 1].index
    stations = mapping[mapping["participant_id"].isin(kept)].groupby("participant_id")["station"].first()
    return stations, int((counts > 1).sum())


PARAMETERS = {"AMB_TEMP": "temperature", "PM2.5": "pm25", "NO2": "no2", "CO": "co", "RH": "rh", "PM10": "pm10",
              "O3": "o3", "SO2": "so2", "WIND_SPEED": "wind_speed", "RAINFALL": "rainfall"}
V1_CHANNELS = ("temperature", "pm25", "no2", "co")
EXTRA_CHANNELS = ("rh", "pm10", "o3", "so2", "wind_speed", "rainfall")
LONG_COLUMNS = ["station", "date_local", "parameter", "n_valid", "n_distinct_hours", "daily_mean_18h", "daily_min",
                "daily_max", "n_special", "rainfall_sum_available", "geo_valid_from", "geo_valid_to"]
AIR_YEARS = range(2014, 2025)
AIR_START, AIR_END = pd.Timestamp("2014-01-01"), pd.Timestamp("2024-12-31")

OUTPUT_COLUMNS = ["station", "date", *V1_CHANNELS, "location_changed", "temp_min", "temp_max", *EXTRA_CHANNELS]


def select_rows(part: pd.DataFrame, stations: set) -> pd.DataFrame:
    """Rows of one year-file for the mapped stations and the ten parameters, with local calendar dates."""
    part = part[part["parameter"].isin(PARAMETERS) & part["station"].isin(stations)].copy()
    part["date"] = calendar_dates(part["date_local"])
    part = part[part["date"].between(AIR_START, AIR_END)]
    if part.duplicated(["station", "date", "parameter"]).any():
        raise ValueError("Duplicate station-day parameter rows")
    return part


def build_air_v2(parts: list[pd.DataFrame], stations: set) -> pd.DataFrame:
    """Station-day table ``OUTPUT_COLUMNS`` from the raw long year-files."""
    air = pd.concat([select_rows(part, stations) for part in parts], ignore_index=True)
    if air.empty or stations - set(air["station"]):
        raise ValueError("Mapped stations are absent from the air-quality source")
    valid = air["n_valid"].between(18, 24) & (air["n_distinct_hours"] <= 24)
    mean = pd.to_numeric(air["daily_mean_18h"], errors="coerce")
    known = air["n_valid"] + pd.to_numeric(air["n_special"], errors="coerce").fillna(0)
    rain_valid = known.between(18, 24) & (air["n_distinct_hours"] <= 24)
    rain = pd.to_numeric(air["rainfall_sum_available"], errors="coerce").fillna(0.0)   # all-NR day: no numeric hour, 0 mm
    air["value"] = mean.where(valid).where(air["parameter"] != "RAINFALL", rain.where(rain_valid))
    lower_bound_days = int(((air["parameter"] == "RAINFALL") & known.between(18, 23)).sum())
    air["version"] = air["geo_valid_from"].astype(str) + "/" + air["geo_valid_to"].astype(str)
    in_base = air["date"].dt.year.between(*BASE_YEARS)
    base_versions = air[in_base].groupby("station")["version"].agg(set)
    air["changed"] = [(not b) and (v not in base_versions.get(s, set())) for s, v, b in
                      zip(air["station"], air["version"], in_base)]
    daily = air.pivot(index=["station", "date"], columns="parameter", values="value").rename(columns=PARAMETERS)
    daily = daily.reindex(columns=[*V1_CHANNELS, *EXTRA_CHANNELS]).reset_index()
    daily.columns.name = None
    changed = air.groupby(["station", "date"])["changed"].any().astype(int).rename("location_changed")
    daily = daily.merge(changed.reset_index(), on=["station", "date"], how="left")
    temperature = air[air["parameter"] == "AMB_TEMP"]
    valid_temperature = valid[temperature.index]
    extremes = pd.DataFrame({"station": temperature["station"], "date": temperature["date"],
                             "temp_min": pd.to_numeric(temperature["daily_min"], errors="coerce").where(valid_temperature),
                             "temp_max": pd.to_numeric(temperature["daily_max"], errors="coerce").where(valid_temperature)})
    daily = daily.merge(extremes, on=["station", "date"], how="left")
    result = daily[OUTPUT_COLUMNS].sort_values(["station", "date"]).reset_index(drop=True)
    result.attrs["rainfall_lower_bound_station_days"] = lower_bound_days
    return result
