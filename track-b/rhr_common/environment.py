"""Station environment features (family E), their placebos (Ep*) and the oracle (EO) columns."""
from __future__ import annotations

import numpy as np
import pandas as pd

from rhr_common.air import BASE_YEARS, climatology, past_mean
from rhr_common.garmin import season_day

CHANNELS = ("temperature", "rh", "pm25", "pm10", "no2", "co", "o3", "so2", "wind_speed", "rainfall")
DERIVED = ("apptemp",)

BLOCKS = ((0, 1), (2, 6), (7, 13), (14, 29))
PLACEBO_SHIFTS = (1092, 1456, 1820)
TRAIN_WINDOW = (pd.Timestamp("2020-05-28"), pd.Timestamp("2021-12-30"))
HEAT_QUANTILE, COLD_QUANTILE = 0.90, 0.10
COVERAGE = 0.8


def apparent_temperature(temperature: pd.Series, rh: pd.Series) -> pd.Series:
    """Steadman simplified (no wind): ``T + 0.33 e - 4`` with vapour pressure ``e`` (hPa) from T (degC) and RH (%)."""
    vapour = rh / 100.0 * 6.105 * np.exp(17.27 * temperature / (237.7 + temperature))
    return temperature + 0.33 * vapour - 4.0


def station_frames(air: pd.DataFrame) -> dict:
    """Calendar-complete per-station frames: ``channels`` (rainfall as log1p, plus ``apptemp``) and raw ``temp_*``."""
    if air.duplicated(["station", "date"]).any():
        raise ValueError("Duplicate station-date rows")
    result = {}
    for station, group in air.groupby("station", sort=True):
        frame = group.assign(date=pd.to_datetime(group["date"]).dt.normalize()).set_index("date").sort_index()
        calendar = pd.date_range(frame.index.min(), frame.index.max(), freq="D")
        frame = frame.reindex(calendar)
        frame.index.name = "date"
        channels = frame[[c for c in CHANNELS if c in frame.columns]].astype(float).copy()
        if "rainfall" in channels:
            channels["rainfall"] = np.log1p(channels["rainfall"].where(channels["rainfall"] >= 0))
        if {"temperature", "rh"} <= set(channels.columns):
            channels["apptemp"] = apparent_temperature(channels["temperature"], channels["rh"])
        raw = frame[[c for c in ("temperature", "temp_min", "temp_max") if c in frame.columns]].astype(float)
        result[station] = {"channels": channels, "raw": raw}
    return result


def channel_anomalies(frames: dict, base_years=BASE_YEARS) -> tuple[dict, dict, dict]:
    """``(anomaly frames per station, scales per channel, climatology)``; same arithmetic as ``air.anomalies``."""
    series = {station: parts["channels"] for station, parts in frames.items()}
    clim = climatology(series, base_years)
    deviations = {}
    for station, frame in series.items():
        doys = season_day(frame.index)
        deviation = pd.DataFrame(index=frame.index)
        for channel in frame.columns:
            deviation[channel] = frame[channel].to_numpy(dtype=float) - clim[(station, channel)][doys]
        deviations[station] = deviation
    scales = {}
    for channel in (*CHANNELS, *DERIVED):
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
    return result, scales, clim


def run_length(flag: pd.Series) -> pd.Series:
    """Number of consecutive true days ending at each day (0 where false or unknown)."""
    values = flag.fillna(False).to_numpy(dtype=bool)
    positions = np.arange(len(values))
    last_false = np.maximum.accumulate(np.where(values, -1, positions))
    return pd.Series(np.where(values, positions - last_false, 0).astype(float), index=flag.index)


def train_thresholds(anomaly_frames: dict, window=TRAIN_WINDOW) -> dict:
    """Pooled train-period p90 / p10 of the temperature anomaly (heat and cold run definitions)."""
    pooled = []
    for frame in anomaly_frames.values():
        if "temperature" in frame.columns:
            values = frame.loc[(frame.index >= window[0]) & (frame.index <= window[1]), "temperature"]
            pooled.append(values.to_numpy(dtype=float))
    values = np.concatenate(pooled) if pooled else np.empty(0)
    values = values[np.isfinite(values)]
    if values.size == 0:
        return {"heat": None, "cold": None}
    return {"heat": float(np.quantile(values, HEAT_QUANTILE)), "cold": float(np.quantile(values, COLD_QUANTILE))}


def _station_columns(frames: dict, anomaly_frames: dict, station: str, thresholds: dict) -> pd.DataFrame:
    """All real-time columns of one station: daily ``env_`` values, lag blocks ``e_`` and event features."""
    anomaly, raw = anomaly_frames[station], frames[station]["raw"]
    columns = {}
    for channel in anomaly.columns:
        columns[f"env_{channel}"] = anomaly[channel]
    if "temperature" in raw.columns:
        columns["env_temp_drop1"] = raw["temperature"].shift(1) - raw["temperature"]
    if {"temp_min", "temp_max"} <= set(raw.columns):
        columns["env_diurnal"] = raw["temp_max"] - raw["temp_min"]
    for channel in CHANNELS:
        if channel not in anomaly.columns:
            continue
        for first, last in BLOCKS:
            columns[f"e_{channel}_{first}_{last}"] = past_mean(anomaly[channel], first, last, COVERAGE)
    if "temperature" in raw.columns:
        columns["e_temp_drop1"] = columns["env_temp_drop1"]
        columns["e_temp_drop3"] = raw["temperature"].shift(3) - raw["temperature"]
    if "env_diurnal" in columns:
        columns["e_diurnal"] = columns["env_diurnal"]
    if "temperature" in anomaly.columns and thresholds["heat"] is not None:
        temperature = anomaly["temperature"]
        columns["e_heat_run"] = run_length(temperature >= thresholds["heat"])
        columns["e_cold_run"] = run_length(temperature <= thresholds["cold"])
    if "apptemp" in anomaly.columns:
        columns["e_apptemp_0_1"] = past_mean(anomaly["apptemp"], 0, 1, COVERAGE)
    return pd.DataFrame(columns, index=anomaly.index)


def _oracle_columns(frames: dict, anomaly_frames: dict, station: str) -> pd.DataFrame:
    anomaly, raw = anomaly_frames[station], frames[station]["raw"]
    columns = {}
    if "temperature" in anomaly.columns:
        columns["eo_temperature_t1"] = anomaly["temperature"].shift(-1)
        columns["eo_temp_drop_t1"] = raw["temperature"] - raw["temperature"].shift(-1)
    if "apptemp" in anomaly.columns:
        columns["eo_apptemp_t1"] = anomaly["apptemp"].shift(-1)
    if "pm25" in anomaly.columns:
        columns["eo_pm25_t1"] = anomaly["pm25"].shift(-1)
    return pd.DataFrame(columns, index=anomaly.index)


def environment_table(air: pd.DataFrame) -> tuple[pd.DataFrame, dict]:
    """Station-day table keyed by ``station`` and ``date`` plus the fitted constants (scales, thresholds).

    Columns: ``env_*`` (daily anomaly / event values at day t), ``e_*`` (lag blocks and events), the placebo versions
    of both (``envp<m>_*`` / ``ep<m>_*``: the real value of ``m`` days earlier, week-aligned) and the oracle ``eo_*``.
    """
    frames = station_frames(air)
    anomaly_frames, scales, _ = channel_anomalies(frames)
    thresholds = train_thresholds(anomaly_frames)
    pieces = []
    for station in frames:
        real = _station_columns(frames, anomaly_frames, station, thresholds)
        parts = [real, _oracle_columns(frames, anomaly_frames, station)]
        for shift in PLACEBO_SHIFTS:
            moved = real.shift(periods=shift, freq="D")
            moved = moved.reindex(real.index)
            moved.columns = [name.replace("env_", f"envp{shift}_", 1) if name.startswith("env_")
                             else f"ep{shift}_" + name[2:] for name in real.columns]
            parts.append(moved)
        table = pd.concat(parts, axis=1)
        table.insert(0, "station", station)
        pieces.append(table.rename_axis("date").reset_index())
    info = {"scales": scales, "thresholds": thresholds, "channels_kept": sorted(c for c, s in scales.items() if s)}
    return pd.concat(pieces, ignore_index=True), info
