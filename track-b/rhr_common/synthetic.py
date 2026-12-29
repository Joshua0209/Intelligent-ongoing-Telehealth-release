"""Synthetic worlds for the tests: raw sources, prepared inputs and small panels. Nothing here reads real data."""
from __future__ import annotations

from functools import lru_cache

import numpy as np
import pandas as pd
from scipy.signal import lfilter

from rhr_common.air import AIR_START, anomalies, climatology, exposure_table, station_series
from rhr_common.panels import Inputs
from rhr_common.prepare import build_inputs
from rhr_common.static import SOURCE_COLUMNS

PERIOD = (pd.Timestamp("2020-05-28"), pd.Timestamp("2023-03-31"))
MAPPING_END = pd.Timestamp("2021-12-31")
AIR_END = pd.Timestamp("2023-06-30")
SEASON = {"AMB_TEMP": (24.0, 8.0, 1.5), "RH": (75.0, 6.0, 5.0), "PM2.5": (15.0, 5.0, 3.0), "PM10": (30.0, 8.0, 6.0),
          "NO2": (12.0, 3.0, 2.0), "CO": (0.5, 0.1, 0.05), "O3": (30.0, 8.0, 5.0), "SO2": (2.0, 0.5, 0.4),
          "WIND_SPEED": (2.0, 0.5, 0.4)}
EXTRA_PARAMETERS = ("NOx", "NMHC")


def station_names(n_stations: int) -> list[str]:
    return [f"S{k}" for k in range(n_stations)]


def make_air_long(n_stations: int = 4, seed: int = 1, end: pd.Timestamp = AIR_END) -> pd.DataFrame:
    """Raw long year-file rows (all years concatenated) with the columns ``prepare`` reads."""
    rng = np.random.default_rng(seed)
    dates = pd.date_range(AIR_START, end, freq="D")
    doy = dates.day_of_year.to_numpy()
    frames = []
    for k, station in enumerate(station_names(n_stations)):
        for parameter in (*SEASON, "RAINFALL", *EXTRA_PARAMETERS):
            n = len(dates)
            if parameter == "RAINFALL":
                wet = rng.random(n) < 0.45 + 0.1 * np.sin(2 * np.pi * doy / 365.25)
                mean = np.zeros(n)
                total = np.where(wet, rng.gamma(1.2, 8.0, n), 0.0)
            else:
                base, amplitude, noise = SEASON.get(parameter, (5.0, 1.0, 0.5))
                ar = lfilter([1.0], [1.0, -0.6], rng.normal(0, noise, n))
                mean = np.maximum(base + 0.1 * k + amplitude * np.sin(2 * np.pi * doy / 365.25) + ar, 0.05)
                if parameter == "RH":
                    mean = np.minimum(mean, 100.0)
                total = np.full(n, np.nan)
            n_valid = np.where(rng.random(n) < 0.03, 12, 24)
            rain_partial = (rng.random(n) < 0.05) & (parameter == "RAINFALL")
            n_special = np.zeros(n, dtype=int)
            available = np.full(n, np.nan)
            if parameter == "RAINFALL":
                n_valid = np.where(rain_partial, 20, 24)
                available = total.copy()
                early = dates.year.to_numpy() <= 2017                 # 2014-2017: dry hours are coded special (NR)
                dry = early & (total == 0)
                n_special = np.where(dry, 24, 0)
                n_valid = np.where(dry, 0, n_valid)
                available = np.where(dry, np.nan, available)
            frame = pd.DataFrame({
                "station": station, "date_local": dates, "parameter": parameter, "n_valid": n_valid,
                "daily_mean_18h": mean, "daily_min": mean - 2.0, "daily_max": mean + 3.0, "n_special": n_special,
                "rainfall_sum_available": available,
                "geo_valid_from": "2010-01-01", "geo_valid_to": "2100-01-01"})
            frame["n_distinct_hours"] = frame["n_valid"] + frame["n_special"]
            frames.append(frame)
    return pd.concat(frames, ignore_index=True)


def make_mapping(n_people: int, n_stations: int) -> pd.DataFrame:
    """Person -> station rows over the first period; the last person is seen at two stations (excluded by the rule)."""
    dates = pd.date_range(PERIOD[0], MAPPING_END, freq="D")
    rows = []
    for person in range(n_people):
        station = f"S{person % n_stations}"
        rows.append(pd.DataFrame({"station": station, "participant_id": f"P{person:03d}", "date": dates}))
        if person == n_people - 1:
            half = dates[len(dates) // 2:]
            rows.append(pd.DataFrame({"station": f"S{(person + 1) % n_stations}", "participant_id": f"P{person:03d}",
                                      "date": half}))
    return pd.concat(rows, ignore_index=True)


def make_garmin_raw(n_people: int = 24, seed: int = 2, period=PERIOD) -> pd.DataFrame:
    """Raw combined-Garmin rows with the source column names, sentinels (-1, 0) and a few missing days."""
    rng = np.random.default_rng(seed)
    dates = pd.date_range(*period, freq="D")
    n = len(dates)
    shared = np.zeros(n)
    for start in rng.choice(n - 5, size=12, replace=False):         # shared episodes: a cohort signal exists
        shared[start:start + int(rng.integers(2, 5))] += rng.uniform(3.0, 6.0)
    frames = []
    for person in range(n_people):
        level = 60.0 + rng.normal(0, 4)
        noise = lfilter([1.0], [1.0, -0.5], rng.normal(0, 1.5, n))
        own = np.zeros(n)
        for start in rng.choice(n - 5, size=6, replace=False):
            own[start:start + int(rng.integers(2, 5))] += rng.uniform(3.0, 7.0)
        responds = rng.random() < 0.6
        rhr = level + noise + own + (shared if responds else 0.0)
        rhr = np.where(rng.random(n) < 0.04, np.nan, rhr)
        rhr = np.where(rng.random(n) < 0.005, -1.0, rhr)
        steps = np.where(rng.random(n) < 0.03, 0.0, 5000 + rng.normal(0, 800, n))
        sleep = np.where(rng.random(n) < 0.05, 0.0, (7 + rng.normal(0, 0.6, n)) * 3600)
        bed_local = 23.0 + rng.normal(0, 0.8, n)                     # local clock hour (may pass midnight)
        epoch = 1.6e9 + np.arange(n) * 86400.0 + ((bed_local - 8.0) % 24.0) * 3600.0
        frame = pd.DataFrame({
            "participant_id": f"P{person:03d}", "calendardate": dates.strftime("%Y-%m-%d"),
            "restingheartrateinbeatsperminute": rhr, "steps": steps, "averagestresslevel": 30 + rng.normal(0, 5, n),
            "sleepdurationinseconds": sleep,
            "minheartrateinbeatsperminute": rhr - 8 + rng.normal(0, 1, n),
            "maxheartrateinbeatsperminute": rhr + 60 + rng.normal(0, 6, n),
            "averageheartrateinbeatsperminute": rhr + 10 + rng.normal(0, 2, n),
            "distanceinmeters": steps * 0.7 + rng.normal(0, 200, n), "floorsclimbed": rng.poisson(8, n).astype(float),
            "maxstresslevel": np.where(rng.random(n) < 0.02, -1.0, 70 + rng.normal(0, 8, n)),
            "stressdurationinseconds": rng.uniform(20000, 40000, n),
            "reststressdurationinseconds": rng.uniform(8000, 15000, n),
            "activitystressdurationinseconds": rng.uniform(2000, 8000, n),
            "lowstressdurationinseconds": rng.uniform(8000, 15000, n),
            "mediumstressdurationinseconds": rng.uniform(3000, 9000, n),
            "highstressdurationinseconds": np.where(rng.random(n) < 0.01, -1.0, rng.uniform(300, 4000, n)),
            "deepsleepdurationinseconds": sleep * 0.2, "lightsleepdurationinseconds": sleep * 0.5,
            "remsleepinseconds": sleep * 0.2, "awakedurationinseconds": sleep * 0.05,
            "unmeasurablesleepinseconds": sleep * 0.05, "starttimeinseconds": epoch})
        frames.append(frame)
    return pd.concat(frames, ignore_index=True)


def make_wide(n_people: int = 24, seed: int = 3) -> pd.DataFrame:
    """Wide clinical table: several rows per person, mixed ID columns, text columns that must never be exported."""
    rng = np.random.default_rng(seed)
    rows = []
    for person in range(n_people - 2):                                # the last two persons have no static record
        values = {"sex": person % 2, "age": 60 + person, "ageg": int(person >= 12), "bmi": 22 + rng.normal(0, 3),
                  "bmig": int(person % 3 == 0), "htn": int(rng.random() < 0.4), "dm": int(rng.random() < 0.15),
                  "heartdz": int(rng.random() < 0.1), "pasetotalscore": 90 + rng.normal(0, 30),
                  "pasetotalscoreg": int(person % 2 == 0), "Number of adaptive behaviors": int(rng.integers(4, 12)),
                  "經常在意天氣": 1, "A3.　針對非常炎熱天氣對健康狀況的影響評分": int(rng.integers(1, 6)),
                  "A4_15.　吹冷氣(包括自家與公共場所)": int(rng.random() < 0.9),
                  "A4_05.　天氣炎熱自我適應方法_待在室內或家裡": int(rng.random() < 0.5)}
        for repeat in range(3):
            row = {c: str(v) for c, v in values.items()}
            row["IDx"] = f"P{person:03d}"
            row["ID"] = f"P{person:03d}" if repeat else None
            row["IDxx"] = row["IDu"] = row["IDuu"] = None
            row["free_text_answer"] = "never exported text"
            rows.append(row)
    rows.append({"ID": "UNKNOWN", "IDx": "UNKNOWN", "sex": "1", "free_text_answer": "x"})
    return pd.DataFrame(rows).reindex(columns=[*SOURCE_COLUMNS, "free_text_answer"])


def make_raw_sources(seed: int = 0, n_people: int = 24, n_stations: int = 4, end: pd.Timestamp = PERIOD[1]) -> dict:
    mapping = make_mapping(n_people, n_stations)
    air_long = make_air_long(n_stations, seed + 100)
    parts = [air_long[air_long["date_local"].dt.year == year] for year in sorted(air_long["date_local"].dt.year.unique())]
    return {"mapping": mapping, "garmin_raw": make_garmin_raw(n_people, seed + 2, (PERIOD[0], end)),
            "wide": make_wide(n_people, seed + 3), "air_parts": parts, "stations": set(station_names(n_stations))}


def make_inputs(seed: int = 0, n_people: int = 24, n_stations: int = 4) -> Inputs:
    """Synthetic ``Inputs`` (garmin_v2, air_v2, static, calendar, mapping) in the real v2 schema."""
    inputs, _ = build_inputs(make_raw_sources(seed, n_people, n_stations))
    return inputs


@lru_cache(maxsize=2)
def cached_inputs(seed: int = 0) -> Inputs:
    """Process-wide shared ``make_inputs(seed)`` for tests (treat as read-only; its feature cache is reused)."""
    return make_inputs(seed)


LEGACY_AIR_START, LEGACY_AIR_END = pd.Timestamp("2014-01-01"), pd.Timestamp("2022-02-28")
LEGACY_PERIOD = (pd.Timestamp("2020-05-28"), pd.Timestamp("2021-12-31"))
LEGACY_SEASON = {"temperature": (25.0, 8.0, 1.5), "pm25": (15.0, 5.0, 3.0), "no2": (12.0, 3.0, 2.0), "co": (0.5, 0.1, 0.05)}


def make_air(n_stations: int = 4, seed: int = 1, end: pd.Timestamp = LEGACY_AIR_END) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    dates = pd.date_range(LEGACY_AIR_START, end, freq="D")
    doy = dates.day_of_year.to_numpy()
    frames = []
    for k in range(n_stations):
        data = {"station": f"S{k}", "date": dates}
        for channel, (base, amplitude, noise) in LEGACY_SEASON.items():
            ar = lfilter([1.0], [1.0, -0.6], rng.normal(0, noise, len(dates)))
            data[channel] = base + 0.1 * k + amplitude * np.sin(2 * np.pi * doy / 365.25) + ar
        frames.append(pd.DataFrame(data))
    return pd.concat(frames, ignore_index=True)


def make_world(n_people: int = 40, n_stations: int = 4, seed: int = 2, *, beta: dict | None = None,
               seasonal_rhr: float = 0.0, steps: float = 5000.0, period=LEGACY_PERIOD, air_end=LEGACY_AIR_END):
    """Returns ``(garmin, mapping, air)``.

    RHR = person level + ``seasonal_rhr`` * sin(season) + sum of ``beta[column] * exposure`` + AR(1) noise, where
    ``beta`` maps exposure-table columns (for example ``"co__w1_7"``) to a bpm-per-unit coefficient and the exposures
    are computed by the analysis code itself, so a correct estimator must recover the coefficient.
    """
    rng = np.random.default_rng(seed)
    air = make_air(n_stations, seed + 100, air_end)
    table = exposure_table(station_series(air), anomalies(station_series(air), climatology(station_series(air)))[0])
    table = table.set_index(["station", "date"])
    dates = pd.date_range(*period, freq="D")
    doy = dates.day_of_year.to_numpy()
    garmin, mapping = [], []
    for person in range(n_people):
        pid, station = f"P{person:03d}", f"S{person % n_stations}"
        level = 60.0 + rng.normal(0, 4)
        noise = lfilter([1.0], [1.0, -0.5], rng.normal(0, 1.5, len(dates)))
        rhr = level + seasonal_rhr * np.sin(2 * np.pi * doy / 365.25) + noise
        for column, coefficient in (beta or {}).items():
            values = table.loc[station, column].reindex(dates).to_numpy()
            rhr = rhr + coefficient * np.nan_to_num(values)
        garmin.append(pd.DataFrame({"participant_id": pid, "date": dates, "rhr": rhr, "steps": steps}))
        mapping.append(pd.DataFrame({"station": station, "participant_id": pid, "date": dates}))
    return pd.concat(garmin, ignore_index=True), pd.concat(mapping, ignore_index=True), air


def world(seed=2, n_people=24, **kwargs):
    garmin, mapping, air = make_world(n_people=n_people, seed=seed, period=PERIOD, air_end=AIR_END, **kwargs)
    rng = np.random.default_rng(seed + 50)
    garmin = garmin.assign(steps=5000 + rng.normal(0, 800, len(garmin)), stress=30 + rng.normal(0, 5, len(garmin)),
                           sleep_hours=7 + rng.normal(0, 0.6, len(garmin)))
    return garmin, mapping, air
