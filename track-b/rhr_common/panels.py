"""The person x origin-day panel and its feature families, in three layers: the RHR state and labels, the behaviour and
context blocks of the reference (Wave 5) panel, and the extended families on top of it. ``extended_panel`` is the panel
every forecast study uses; ``assert_wave5_equal`` checks it against the reference build."""
from __future__ import annotations

import json
from dataclasses import dataclass, field, replace
from pathlib import Path

import numpy as np
import pandas as pd

from rhr_common.air import anomalies, climatology, past_mean, single_station_persons, station_series
from rhr_common.environment import environment_table, run_length
from rhr_common.garmin import V1_COLUMNS, apply_wear_qc, extra_behavior_features, personal_anomalies

RHR_EVENT_THRESHOLDS = (3.0, 5.0)
BASELINE_DAYS, MIN_BASELINE = 28, 20
RATE_DAYS = 60


def _rhr_features(rhr: pd.Series, baseline_days: int = BASELINE_DAYS, min_baseline: int = MIN_BASELINE) -> pd.DataFrame:
    """State features and labels for one person on a calendar-complete RHR series (QC applied)."""
    window = rhr.rolling(baseline_days, min_periods=min_baseline)
    baseline = window.median()
    mad = window.apply(lambda x: np.nanmedian(np.abs(x - np.nanmedian(x))), raw=True)
    frame = pd.DataFrame({"rhr": rhr, "baseline": baseline, "scale": (1.4826 * mad).clip(lower=1.0)})
    for k in range(7):
        frame[f"dev{k}"] = rhr.shift(k) - baseline
    dev = frame[[f"dev{k}" for k in range(7)]]
    frame["dev_mean7"] = dev.mean(axis=1).where(dev.notna().sum(axis=1) >= 4)
    frame["delta"] = rhr.shift(-1) - baseline
    for threshold in RHR_EVENT_THRESHOLDS:
        key = f"y{int(threshold)}"
        frame[key] = (frame["delta"] >= threshold).astype(float).where(frame["delta"].notna())
        past = ((rhr - baseline.shift(1)) >= threshold).astype(float).where((rhr - baseline.shift(1)).notna())
        frame[f"events{int(threshold)}"] = past.rolling(RATE_DAYS, min_periods=1).sum()
        frame["known"] = past.rolling(RATE_DAYS, min_periods=1).count()
    frame["target_weekday"] = (frame.index + pd.Timedelta(days=1)).day_of_week
    return frame


def rhr_panel(garmin: pd.DataFrame, baseline_days: int = BASELINE_DAYS, min_baseline: int = MIN_BASELINE) -> pd.DataFrame:
    """``baseline_days`` / ``min_baseline``: the personal baseline is the median of that many days (today included),
    needing that many with a value. The defaults are the research's; a model served on a short history uses shorter."""
    qc = apply_wear_qc(garmin)
    pieces = []
    for pid, group in qc.groupby("participant_id", sort=True):
        series = group.assign(date=pd.to_datetime(group["date"]).dt.normalize()).set_index("date").sort_index()
        calendar = pd.date_range(series.index.min(), series.index.max() + pd.Timedelta(days=1), freq="D")
        rhr = pd.to_numeric(series["rhr"], errors="coerce").reindex(calendar)
        frame = _rhr_features(rhr, baseline_days, min_baseline)
        frame = frame.iloc[:-1]                                   # the padded last day only supplies a target
        frame.insert(0, "participant_id", pid)
        frame.index.name = "date"
        pieces.append(frame.reset_index())
    return pd.concat(pieces, ignore_index=True)


def add_weekday_dummies(panel: pd.DataFrame) -> pd.DataFrame:
    result = panel.copy()
    for d in range(1, 7):
        result[f"wd{d}"] = (result["target_weekday"] == d).astype(float)
    return result


SPLITS = {"train": ("2020-05-28", "2021-12-30"), "validation": ("2022-01-01", "2022-06-29"),
          "test": ("2022-07-01", "2024-09-16")}
TRAIN_END = pd.Timestamp(SPLITS["train"][1])
THRESHOLDS = (3, 5, 7, 10)
CHANNELS = ("temperature", "pm25", "no2", "co")
BLOCKS = ((0, 1), (2, 6), (7, 13), (14, 29), (30, 59), (60, 89), (90, 179), (180, 364))

PLACEBO_SHIFTS = (1092, 1456, 1820)
PERSONAL_WINDOWS = (90, 180)
HEAT_COLUMN = "cx_temperature_0_1"
COVERAGE = 0.8


def assign_split(dates: pd.Series, splits: dict = SPLITS) -> pd.Series:
    dates = pd.to_datetime(dates)
    out = pd.Series(pd.NA, index=dates.index, dtype="object")
    for name, (low, high) in splits.items():
        out[(dates >= pd.Timestamp(low)) & (dates <= pd.Timestamp(high))] = name
    return out


def _history(group: pd.DataFrame) -> pd.DataFrame:
    """Personal history of ``dev0 = RHR_t - b_t`` over the last W days (needs half the days)."""
    dev = group.set_index("date")["dev0"]
    columns = {}
    for w in PERSONAL_WINDOWS:
        roll = dev.rolling(w, min_periods=w // 2)
        columns[f"ph{w}_dev_mean"] = roll.mean()
        columns[f"ph{w}_dev_sd"] = roll.std()
        for k in (3, 5):
            columns[f"ph{w}_rate{k}"] = (dev >= k).astype(float).where(dev.notna()).rolling(w, min_periods=w // 2).mean()
    return pd.DataFrame(columns).reset_index()


def behavior_features(garmin: pd.DataFrame, train_end: pd.Timestamp = TRAIN_END, window: int = 60,
                      min_periods: int = 40) -> pd.DataFrame:
    deviations, _ = personal_anomalies(garmin, train_end, window, min_periods)
    pieces = []
    for pid, group in deviations.groupby("participant_id", sort=True):
        group = group.set_index("date").sort_index()
        columns = {}
        for variable in [c for c in group.columns if c != "participant_id"]:
            columns[f"g_{variable}"] = group[variable]
            columns[f"g_{variable}_3d"] = group[variable].rolling(3, min_periods=2).mean()
        frame = pd.DataFrame(columns, index=group.index)
        frame.insert(0, "participant_id", pid)
        pieces.append(frame.reset_index())
    return pd.concat(pieces, ignore_index=True)


def context_table(air: pd.DataFrame) -> pd.DataFrame:
    """Station-day table of real (``cx_``) and placebo (``px<m>_``) lag-block means of the climatology anomalies."""
    frames, _ = anomalies(station_series(air), climatology(station_series(air)))
    pieces = []
    for station, frame in frames.items():
        columns = {}
        for channel in CHANNELS:
            if channel not in frame.columns:
                continue
            for first, last in BLOCKS:
                columns[f"cx_{channel}_{first}_{last}"] = past_mean(frame[channel], first, last, COVERAGE)
                for m, shift in enumerate(PLACEBO_SHIFTS, start=1):
                    moved = frame[channel].shift(periods=shift, freq="D")
                    columns[f"px{m}_{channel}_{first}_{last}"] = past_mean(moved, first, last, COVERAGE)
        table = pd.DataFrame(columns)
        table.insert(0, "station", station)
        pieces.append(table.rename_axis("date").reset_index())
    return pd.concat(pieces, ignore_index=True)


def build_panel(garmin: pd.DataFrame, mapping: pd.DataFrame, air: pd.DataFrame, splits: dict = SPLITS) -> pd.DataFrame:
    stations, _ = single_station_persons(mapping)
    panel = rhr_panel(garmin)
    pieces = []
    for pid, group in panel.groupby("participant_id", sort=True):
        h = _history(group)
        h.insert(0, "participant_id", pid)
        pieces.append(h)
    history = pd.concat(pieces, ignore_index=True)
    panel = panel.merge(history, on=["participant_id", "date"], how="left")
    panel = panel.merge(behavior_features(garmin, pd.Timestamp(splits["train"][1])), on=["participant_id", "date"],
                        how="left")
    panel = panel.merge(stations.rename("station"), left_on="participant_id", right_index=True, how="inner")
    panel = panel.merge(context_table(air), on=["station", "date"], how="left")
    panel["split"] = assign_split(panel["date"], splits)
    eligible = panel["split"].notna() & panel["rhr"].notna() & panel["baseline"].notna() & panel["delta"].notna()
    panel = panel[eligible].sort_values(["participant_id", "date"]).reset_index(drop=True)
    panel = add_weekday_dummies(panel)
    train = panel[panel["split"] == "train"][HEAT_COLUMN]
    sd = train.std()
    panel["heat_z"] = ((panel[HEAT_COLUMN] - train.mean()) / (sd if sd > 0 else 1.0)).fillna(0.0)
    return panel


def feature_sets(panel: pd.DataFrame) -> dict:
    state = [f"dev{k}" for k in range(7)] + ["dev_mean7", "scale"] + [f"wd{d}" for d in range(1, 7)]
    behavior = [c for c in panel.columns if c.startswith("g_")]
    p90 = [c for c in panel.columns if c.startswith("ph90_")]
    p180 = [c for c in panel.columns if c.startswith("ph180_")]
    return {"S": state, "G": behavior, "P90": p90, "P180": p90 + p180}


def labelled_panel(garmin, mapping, air) -> pd.DataFrame:
    panel = build_panel(garmin, mapping, air)
    for k in THRESHOLDS:
        panel[f"y{k}"] = (panel["delta"] >= k).astype(int)
    return panel


PACKAGE_DIR = Path(__file__).resolve().parent
TRACK_B = PACKAGE_DIR.parent
CALENDAR_PATH = PACKAGE_DIR / "calendar_tw.json"
DEFAULT_MAPPING = TRACK_B / "rhr_inputs_v2/.private/inputs/mapping.csv"
DEFAULT_INPUTS = TRACK_B / "rhr_inputs_v2/.private/inputs/v2-001"
AIR_V1_COLUMNS = ["station", "date", "temperature", "pm25", "no2", "co", "location_changed"]
COHORT_THRESHOLDS = (3, 5)
MIN_OTHERS, MIN_OTHERS_STATION = 5, 3
SINCE_CAP = 90
LNY_CLIP = 14

# (baseline_days, min_baseline_days, behavior_days, min_behavior_days) of the research; a model for a short history
# passes shorter ones (``rhr_distribution_short``). They reach the RHR baseline and the behavior anomalies only.
DEFAULT_WINDOWS = (28, 20, 60, 40)
FAMILY_PREFIXES = {"Gp": "gp_", "V": "v_", "C": "c_", "X": ("x_", "xs_"), "E": "e_", "Ep1092": "ep1092_",
                   "Ep1456": "ep1456_", "Ep1820": "ep1820_", "EO": "eo_", "Z": "z_"}


@dataclass
class Inputs:
    """Prepared v2 inputs (real or synthetic) in the exact on-disk schema."""

    garmin_v2: pd.DataFrame
    air_v2: pd.DataFrame
    static: pd.DataFrame
    calendar: dict
    mapping: pd.DataFrame
    _cache: dict = field(default_factory=dict, init=False, repr=False, compare=False)

    @property
    def garmin(self) -> pd.DataFrame:
        """The v1 Garmin columns (the table of the first preparation, see ``prepare.GARMIN_V1``)."""
        return self.garmin_v2[V1_COLUMNS]

    @property
    def air(self) -> pd.DataFrame:
        """The v1 air columns (the table of the first preparation, see ``prepare.AIR_V1``) where present."""
        return self.air_v2[[c for c in AIR_V1_COLUMNS if c in self.air_v2.columns]]

    def with_data(self, **changes) -> Inputs:
        return replace(self, **changes)


def load_calendar(path: Path = CALENDAR_PATH) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def load_inputs(inputs_dir: Path = DEFAULT_INPUTS, mapping_path: Path = DEFAULT_MAPPING,
                calendar_path: Path = CALENDAR_PATH) -> Inputs:
    inputs_dir = Path(inputs_dir)
    garmin = pd.read_csv(inputs_dir / "garmin_daily_v2.csv", dtype={"participant_id": str}, parse_dates=["date"])
    air = pd.read_csv(inputs_dir / "air_daily_v2.csv", dtype={"station": str}, parse_dates=["date"])
    static = pd.read_csv(inputs_dir / "static_v2.csv", dtype={"participant_id": str})
    mapping = pd.read_csv(mapping_path, dtype={"participant_id": str, "station": str}, parse_dates=["date"])
    return Inputs(garmin, air, static, load_calendar(calendar_path), mapping)


# ------------------------------------------------------------------ calendar
def calendar_days(calendar: dict, start=None, end=None) -> pd.DataFrame:
    """Day table ``date, holiday, off_day, makeup_workday, lny_day, typhoon`` (typhoon NaN if unavailable).

    ``holiday``: named holiday / make-up leave day; ``off_day``: any non-working day (incl. weekends);
    ``makeup_workday``: weekend day worked; ``lny_day``: lunar new year's day (初一).
    """
    start = pd.Timestamp(start or calendar["range"][0])
    end = pd.Timestamp(end or calendar["range"][1])
    days = pd.DataFrame({"date": pd.date_range(start, end, freq="D")})
    for name, key in (("holiday", "holidays"), ("off_day", "off_days"), ("makeup_workday", "makeup_workdays"),
                      ("lny_day", "lny_days")):
        days[name] = days["date"].isin(pd.to_datetime(calendar[key])).astype(float)
    typhoon = calendar.get("typhoon", {})
    if typhoon.get("available"):
        days["typhoon"] = days["date"].isin(pd.to_datetime(typhoon["dates"])).astype(float)
    else:
        days["typhoon"] = np.nan
    return days


def _calendar_columns(dates: pd.Series, calendar: dict) -> pd.DataFrame:
    """Family ``C`` for origins ``dates``: calendar facts of t and t+1 (published in advance, so known at t)."""
    day = calendar_days(calendar, pd.Timestamp(calendar["range"][0]) - pd.Timedelta(days=1),
                        pd.Timestamp(calendar["range"][1]) + pd.Timedelta(days=1)).set_index("date")
    today = pd.to_datetime(dates).dt.normalize()
    tomorrow = today + pd.Timedelta(days=1)
    out = pd.DataFrame(index=dates.index)
    out["c_holiday_t0"] = day["holiday"].reindex(today).to_numpy()
    out["c_holiday_t1"] = day["holiday"].reindex(tomorrow).to_numpy()
    out["c_off_t0"] = day["off_day"].reindex(today).to_numpy()
    out["c_off_t1"] = day["off_day"].reindex(tomorrow).to_numpy()
    lny = pd.to_datetime(calendar["lny_days"]).to_numpy("datetime64[D]")
    gap = (lny[None, :] - tomorrow.to_numpy("datetime64[D]")[:, None]).astype(int)
    nearest = gap[np.arange(len(gap)), np.abs(gap).argmin(axis=1)] if len(lny) else np.zeros(len(gap))
    out["c_lny_days"] = np.clip(nearest, -LNY_CLIP, LNY_CLIP).astype(float)
    if calendar.get("typhoon", {}).get("available"):
        out["c_typhoon_t1"] = day["typhoon"].reindex(tomorrow).to_numpy()
    doy = tomorrow.dt.day_of_year.to_numpy()
    out["c_doy_sin"] = np.sin(2 * np.pi * doy / 365.25)
    out["c_doy_cos"] = np.cos(2 * np.pi * doy / 365.25)
    return out


# ------------------------------------------------------------- RHR dynamics
def _slope(window: np.ndarray) -> float:
    ok = np.isfinite(window)
    if ok.sum() < 4:
        return float("nan")
    x = np.arange(len(window), dtype=float)[ok]
    y = window[ok]
    x = x - x.mean()
    return float((x * (y - y.mean())).sum() / (x * x).sum())


def _dynamics(group: pd.DataFrame) -> pd.DataFrame:
    """Family ``V`` for one person on a calendar-complete frame with ``rhr`` and ``dev0``."""
    dev, rhr = group["dev0"], group["rhr"]
    position = np.arange(len(group))
    high = (dev >= 3).fillna(False).to_numpy()
    last = np.maximum.accumulate(np.where(high, position, -1))
    since = np.where(last >= 0, np.minimum(position - last, SINCE_CAP), np.nan)
    frame = pd.DataFrame(index=group.index)
    frame["v_dev_sd7"] = dev.rolling(7, min_periods=4).std()
    frame["v_dev_sd28"] = dev.rolling(28, min_periods=14).std()
    frame["v_rhr_slope7"] = rhr.rolling(7, min_periods=4).apply(_slope, raw=True)
    frame["v_dev_max7"] = dev.rolling(7, min_periods=4).max()
    frame["v_since3"] = since
    frame["v_since3_seen"] = (last >= 0).astype(float)
    frame["v_run3"] = run_length(dev >= 3)
    missing = rhr.isna().astype(float)
    frame["v_miss7"] = missing.rolling(7, min_periods=1).sum()
    frame["v_miss28"] = missing.rolling(28, min_periods=1).sum()
    return frame


def dynamics_features(full: pd.DataFrame) -> pd.DataFrame:
    pieces = []
    for pid, group in full.groupby("participant_id", sort=True):
        group = group.sort_values("date").reset_index(drop=True)
        frame = _dynamics(group)
        frame.insert(0, "date", group["date"])
        frame.insert(0, "participant_id", pid)
        pieces.append(frame)
    return pd.concat(pieces, ignore_index=True)


# ------------------------------------------------------------ cohort signal
def _leave_one_out(full: pd.DataFrame, key, others_needed: int, prefix: str) -> pd.DataFrame:
    """Per person-day mean/fractions of ``dev0`` among the other persons with the same ``key`` columns and known dev0."""
    dev = full["dev0"]
    known = dev.notna()
    own = pd.DataFrame({"n": known.astype(float), "s": dev.fillna(0.0)})
    for k in COHORT_THRESHOLDS:
        own[f"c{k}"] = (dev >= k).astype(float).where(known, 0.0)
    keys = full[key]
    total = own.groupby([keys[c] for c in key]).transform("sum")
    others = total - own
    n = others["n"]
    enough = n >= others_needed
    out = pd.DataFrame(index=full.index)
    out[f"{prefix}_n"] = n
    out[f"{prefix}_mean"] = (others["s"] / n).where(enough)
    for k in COHORT_THRESHOLDS:
        out[f"{prefix}_frac{k}"] = (others[f"c{k}"] / n).where(enough)
    return out


def cohort_features(full: pd.DataFrame, stations: pd.Series) -> pd.DataFrame:
    """Family ``X``: leave-one-out cohort signal at t (and its mean over t-2..t) over all persons / the same station."""
    work = full[["participant_id", "date", "dev0"]].copy()
    work["station"] = work["participant_id"].map(stations)
    result = [work[["participant_id", "date"]]]
    everyone = _leave_one_out(work, ["date"], MIN_OTHERS, "x")
    result.append(everyone)
    same = work[work["station"].notna()]
    station_part = _leave_one_out(same, ["station", "date"], MIN_OTHERS_STATION, "xs").reindex(work.index)
    station_part["xs_n"] = station_part["xs_n"].fillna(0.0)
    result.append(station_part)
    table = pd.concat(result, axis=1)
    smooth = [c for c in table.columns if c.endswith(("_mean", "_frac3", "_frac5"))]
    ordered = table.sort_values(["participant_id", "date"])
    rolled = ordered.groupby("participant_id", sort=False)[smooth].transform(lambda s: s.rolling(3, min_periods=2).mean())
    for column in smooth:
        table[f"{column}_3d"] = rolled[column]
    return table


# ------------------------------------------------------------------- panel
def _rhr_full(inputs: Inputs, windows: tuple = DEFAULT_WINDOWS) -> pd.DataFrame:
    """Wave 3 RHR state on every calendar day of every person (before any eligibility filter)."""
    key = "rhr_full" if windows == DEFAULT_WINDOWS else ("rhr_full", windows[:2])
    if key not in inputs._cache:
        inputs._cache[key] = rhr_panel(inputs.garmin, *windows[:2])
    return inputs._cache[key]


def _environment(inputs: Inputs):
    if "environment" not in inputs._cache:
        inputs._cache["environment"] = environment_table(inputs.air_v2)
    return inputs._cache["environment"]


def _behavior(inputs: Inputs, train_end: pd.Timestamp = TRAIN_END, windows: tuple = DEFAULT_WINDOWS):
    key = ("behavior", train_end) if windows == DEFAULT_WINDOWS else ("behavior", train_end, windows[2:])
    if key not in inputs._cache:
        inputs._cache[key] = (behavior_features(inputs.garmin, train_end, *windows[2:]),
                              extra_behavior_features(inputs.garmin_v2, train_end))
    return inputs._cache[key]


def _wave5_panel(inputs: Inputs, require_label: bool, splits: dict = SPLITS,
                 windows: tuple = DEFAULT_WINDOWS) -> pd.DataFrame:
    """The Wave 5 ``build_panel`` pipeline; ``require_label=False`` keeps origins whose next-day label is unknown."""
    stations, _ = single_station_persons(inputs.mapping)
    full = _rhr_full(inputs, windows)
    pieces = []
    for pid, group in full.groupby("participant_id", sort=True):
        history = _history(group)
        history.insert(0, "participant_id", pid)
        pieces.append(history)
    panel = full.merge(pd.concat(pieces, ignore_index=True), on=["participant_id", "date"], how="left")
    panel = panel.merge(_behavior(inputs, pd.Timestamp(splits["train"][1]), windows)[0], on=["participant_id", "date"],
                        how="left")
    panel = panel.merge(stations.rename("station"), left_on="participant_id", right_index=True, how="inner")
    panel = panel.merge(context_table(inputs.air), on=["station", "date"], how="left")
    panel["split"] = assign_split(panel["date"], splits)
    base = panel["split"].notna() & panel["rhr"].notna() & panel["baseline"].notna()
    labelled = base & panel["delta"].notna()
    # heat_z is scaled on the label-eligible train origins in both modes, so features never depend on the flag
    train = panel.loc[labelled & (panel["split"] == "train"), HEAT_COLUMN]
    sd = train.std()
    mean = train.mean()
    kept = labelled if require_label else base
    panel = panel[kept].sort_values(["participant_id", "date"]).reset_index(drop=True)
    panel = add_weekday_dummies(panel)
    panel["heat_z"] = ((panel[HEAT_COLUMN] - mean) / (sd if sd > 0 else 1.0)).fillna(0.0)
    return panel


def extended_panel(inputs: Inputs, require_label: bool = True, splits: dict = SPLITS,
                   windows: tuple = DEFAULT_WINDOWS) -> pd.DataFrame:
    """Wave 5 panel (same rows, keys, columns, values) plus families Gp, V, C, X, E, Ep*, EO and Z.

    ``require_label=False`` keeps every day with ``rhr`` and ``baseline`` inside the three split ranges (for origins
    whose label is unknown, ``delta`` and ``y*`` are NaN); features at ``t`` do not depend on the flag.
    ``splits`` defaults to the Wave 5 split; every train-only constant (personal Garmin scales, ``heat_z``) follows
    ``splits["train"][1]``. ``windows`` are the baseline and behavior windows (``DEFAULT_WINDOWS`` are the research's):
    every RHR deviation, the personal baseline, the dynamics and cohort families and the Garmin behavior anomalies
    follow them; the environment, calendar and static families do not depend on them.
    """
    panel = _wave5_panel(inputs, require_label, splits, windows)
    full = _rhr_full(inputs, windows)
    keys = ["participant_id", "date"]
    stations, _ = single_station_persons(inputs.mapping)
    _, (gp, _scales) = _behavior(inputs, pd.Timestamp(splits["train"][1]), windows)
    panel = panel.merge(gp, on=keys, how="left")
    panel = panel.merge(dynamics_features(full), on=keys, how="left")
    panel = panel.merge(cohort_features(full, stations), on=keys, how="left")
    panel = pd.concat([panel, _calendar_columns(panel["date"], inputs.calendar)], axis=1)
    table, _ = _environment(inputs)
    columns = [c for c in table.columns if c.startswith(("e_", "ep", "eo_")) and not c.startswith("env")]
    panel = panel.merge(table[["station", "date", *columns]], on=["station", "date"], how="left")
    z = inputs.static.rename(columns={c: f"z_{c}" for c in inputs.static.columns if c != "participant_id"})
    return panel.merge(z, on="participant_id", how="left")


def families(panel: pd.DataFrame) -> dict:
    """Column lists per family; ``S, G, P90, P180`` are the Wave 5 sets, the others are resolved by prefix."""
    result = dict(feature_sets(panel))
    for name, prefix in FAMILY_PREFIXES.items():
        result[name] = [c for c in panel.columns if c.startswith(prefix)]
    return result


def assert_wave5_equal(panel: pd.DataFrame, inputs: Inputs) -> None:
    """The extended panel must reproduce Wave 5 ``build_panel`` on identical inputs (keys and every Wave 5 column)."""
    reference = build_panel(inputs.garmin, inputs.mapping, inputs.air)
    if len(reference) != len(panel):
        raise AssertionError("Row count differs from the Wave 5 panel")
    pd.testing.assert_frame_equal(panel[list(reference.columns)].reset_index(drop=True), reference, check_exact=False,
                                  rtol=1e-12, atol=1e-12)


def fit_info(inputs: Inputs, splits: dict = SPLITS) -> dict:
    """Train-only constants used by the features (for audits and leakage tests).

    The personal Garmin scales (``g_``, ``gp_``) follow ``splits["train"][1]``. The environment family keeps the fixed
    Wave 8 train window (``environment_v2.TRAIN_WINDOW``, ending 2021-12-30); for a longer train that window lies inside
    the train, so it never reads validation or test data.
    """
    train_end = pd.Timestamp(splits["train"][1])
    _, (_, gp_scales) = _behavior(inputs, train_end)
    _, info = _environment(inputs)
    _, v1_scales = personal_anomalies(inputs.garmin, train_end)
    return {"gp_scales": gp_scales, "g_scales": v1_scales, "env_scales": info["scales"],
            "env_thresholds": info["thresholds"], "env_channels_kept": info["channels_kept"],
            "train_end": str(train_end.date()), "splits": splits}
