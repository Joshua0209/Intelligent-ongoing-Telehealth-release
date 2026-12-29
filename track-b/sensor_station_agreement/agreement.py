"""Agreement statistics between a personal sensor and a fixed reference station.

Pure functions over numpy arrays; no I/O. ``d = sensor - station`` throughout, so a positive bias means the sensor
reads higher. Every threshold here is frozen in PROTOCOL.md.
"""
from __future__ import annotations

import zlib
from dataclasses import dataclass

import numpy as np

SEED = 20261221
BOOTSTRAPS = 2000
MIN_PAIRS = 48
MIN_BAND_PAIRS = 12
MIN_STATIONS_ACROSS = 4
MIN_CI_DAYS = 3
MIN_RANGE_HOURS = 20
MIN_RANGE_DAYS = 3
MAX_UNDEFINED_R_SHARE = 0.05
LOA_Z = 1.96
MAGNUS_A = 17.62
MAGNUS_B = 243.12  # degC
BANDS = (("night", 22, 6), ("morning", 6, 10), ("midday", 10, 16), ("evening", 16, 22))
# |d| thresholds: (inside tight, inside loose, beyond far)
WITHIN = {"temp_c": (1.0, 2.0, 3.0), "dew_point_c": (1.0, 2.0, 3.0), "rh_pct": (5.0, 10.0, 20.0)}


@dataclass(frozen=True)
class Pairs:
    """Matched sensor/station values: one entry per station stamp where both are valid."""

    sensor: np.ndarray
    station: np.ndarray
    day: np.ndarray  # integer report-day id (the bootstrap block)
    hour: np.ndarray  # local hour of the station stamp, 0..23

    @property
    def n(self) -> int:
        return int(self.sensor.size)

    @property
    def n_days(self) -> int:
        return int(np.unique(self.day).size)


def make_pairs(sensor, station, day, hour) -> Pairs:
    sensor, station, day, hour = (np.asarray(a) for a in (sensor, station, day, hour))
    keep = np.isfinite(sensor) & np.isfinite(station)
    return Pairs(sensor[keep].astype(float), station[keep].astype(float), day[keep], hour[keep])


def dew_point(temp_c, rh_pct) -> np.ndarray:
    """Magnus dew point (degC); NaN when temperature or humidity is missing or humidity is not positive."""
    temp = np.asarray(temp_c, dtype=float)
    rh = np.asarray(rh_pct, dtype=float)
    out = np.full(temp.shape, np.nan)
    ok = np.isfinite(temp) & np.isfinite(rh) & (rh > 0)
    gamma = np.log(rh[ok] / 100.0) + MAGNUS_A * temp[ok] / (MAGNUS_B + temp[ok])
    out[ok] = MAGNUS_B * gamma / (MAGNUS_A - gamma)
    return out


def band_mask(hour: np.ndarray, start: int, end: int) -> np.ndarray:
    return (hour >= start) | (hour < end) if start > end else (hour >= start) & (hour < end)


def _rank_average(values: np.ndarray) -> np.ndarray:
    _, inverse, counts = np.unique(values, return_inverse=True, return_counts=True)
    return (np.cumsum(counts) - (counts - 1) / 2.0)[inverse]


def pearson(x: np.ndarray, y: np.ndarray) -> float | None:
    if x.size < 3:
        return None
    xc, yc = x - x.mean(), y - y.mean()
    denom = float(np.sqrt((xc * xc).sum() * (yc * yc).sum()))
    return float((xc * yc).sum() / denom) if denom > 1e-12 else None


def spearman(x: np.ndarray, y: np.ndarray) -> float | None:
    return pearson(_rank_average(x), _rank_average(y)) if x.size >= 3 else None


def _round(value, digits: int = 4):
    return None if value is None else round(float(value), digits)


def point_stats(pairs: Pairs, variable: str) -> dict:
    """Bias, spread, error, correlation, regression and in-range shares of ``d = sensor - station``."""
    n = pairs.n
    d = pairs.sensor - pairs.station
    bias = float(d.mean())
    sd = float(d.std(ddof=1)) if n > 1 else None
    tight, loose, far = WITHIN[variable]
    abs_d = np.abs(d)
    slope = intercept = None
    if float(np.ptp(pairs.station)) > 1e-12:
        slope, intercept = (float(v) for v in np.polyfit(pairs.station, pairs.sensor, 1))
    return {
        "n": n,
        "days": pairs.n_days,
        "bias": _round(bias),
        "median_diff": _round(np.median(d)),
        "sd_diff": _round(sd),
        "loa_low": _round(None if sd is None else bias - LOA_Z * sd),
        "loa_high": _round(None if sd is None else bias + LOA_Z * sd),
        "mae": _round(abs_d.mean()),
        "rmse": _round(np.sqrt((d * d).mean())),
        "pearson_r": _round(pearson(pairs.sensor, pairs.station)),
        "spearman_rho": _round(spearman(pairs.sensor, pairs.station)),
        "slope": _round(slope),
        "intercept": _round(intercept),
        "share_within_tight": _round((abs_d <= tight).mean()),
        "share_within_loose": _round((abs_d <= loose).mean()),
        "share_beyond_far": _round((abs_d > far).mean()),
        "thresholds": {"tight": tight, "loose": loose, "far": far},
    }


def _day_sums(pairs: Pairs) -> np.ndarray:
    """Per-day sufficient statistics: n, S, T, SS, TT, ST (centred), sum d, sum |d|, sum d^2."""
    s0, t0 = pairs.sensor.mean(), pairs.station.mean()
    rows = []
    for day in np.unique(pairs.day):
        m = pairs.day == day
        s, t, d = pairs.sensor[m] - s0, pairs.station[m] - t0, pairs.sensor[m] - pairs.station[m]
        rows.append([m.sum(), s.sum(), t.sum(), (s * s).sum(), (t * t).sum(), (s * t).sum(),
                     d.sum(), np.abs(d).sum(), (d * d).sum()])
    return np.array(rows, dtype=float)


def cell_seed(*key: str) -> list[int]:
    return [SEED, zlib.crc32("|".join(key).encode())]


def day_block_ci(pairs: Pairs, rng: np.random.Generator, repetitions: int = BOOTSTRAPS) -> dict:
    """95% percentile intervals for bias, MAE, RMSE and Pearson r, resampling whole report days with replacement."""
    empty = {"bias": None, "mae": None, "rmse": None, "pearson_r": None}
    days = pairs.n_days
    if days < MIN_CI_DAYS:
        return {"days": days, **empty}
    sums = _day_sums(pairs)
    pick = rng.integers(0, days, size=(repetitions, days))
    tot = sums[pick].sum(axis=1)
    n = tot[:, 0]
    with np.errstate(divide="ignore", invalid="ignore"):
        denom = np.sqrt((n * tot[:, 3] - tot[:, 1] ** 2) * (n * tot[:, 4] - tot[:, 2] ** 2))
        r = np.where(denom > 1e-9, (n * tot[:, 5] - tot[:, 1] * tot[:, 2]) / denom, np.nan)
        draws = {"bias": tot[:, 6] / n, "mae": tot[:, 7] / n, "rmse": np.sqrt(tot[:, 8] / n), "pearson_r": r}
    out: dict = {"days": days, "repetitions": repetitions}
    for name, values in draws.items():
        finite = values[np.isfinite(values)]
        if finite.size < values.size * (1 - MAX_UNDEFINED_R_SHARE):
            out[name] = None
        else:
            low, high = np.percentile(finite, [2.5, 97.5])
            out[name] = [_round(low), _round(high)]
    return out


def band_stats(pairs: Pairs) -> dict:
    out = {}
    for name, start, end in BANDS:
        mask = band_mask(pairs.hour, start, end)
        n = int(mask.sum())
        if n < MIN_BAND_PAIRS:
            out[name] = {"n": n, "withheld": f"n<{MIN_BAND_PAIRS}"}
            continue
        d = pairs.sensor[mask] - pairs.station[mask]
        out[name] = {"n": n, "bias": _round(d.mean()), "mae": _round(np.abs(d).mean())}
    return out


def daily_range_stats(pairs: Pairs) -> dict:
    """Day-by-day range (max - min) of sensor and station on days with enough matched hours."""
    sensor_range, station_range = [], []
    for day in np.unique(pairs.day):
        m = pairs.day == day
        if m.sum() >= MIN_RANGE_HOURS:
            sensor_range.append(np.ptp(pairs.sensor[m]))
            station_range.append(np.ptp(pairs.station[m]))
    if len(sensor_range) < MIN_RANGE_DAYS:
        return {"days": len(sensor_range), "withheld": f"days<{MIN_RANGE_DAYS}"}
    s, t = np.array(sensor_range), np.array(station_range)
    ratio = s[t > 0] / t[t > 0]
    return {"days": len(s), "sensor_range_median": _round(np.median(s)), "station_range_median": _round(np.median(t)),
            "range_diff_median": _round(np.median(s - t)), "range_ratio_median": _round(np.median(ratio)) if ratio.size else None}


def station_spread(series: dict[str, np.ndarray], primary: str) -> dict:
    """How far apart the reference stations are: against the primary station and across all of them."""
    out: dict = {"versus_primary": {}}
    base = series[primary]
    for name, values in series.items():
        if name == primary:
            continue
        keep = np.isfinite(values) & np.isfinite(base)
        if keep.sum() < MIN_PAIRS:
            out["versus_primary"][name] = {"n": int(keep.sum()), "withheld": f"n<{MIN_PAIRS}"}
            continue
        gap = np.abs(values[keep] - base[keep])
        out["versus_primary"][name] = {"n": int(keep.sum()), "median_abs": _round(np.median(gap)),
                                       "p90_abs": _round(np.percentile(gap, 90))}
    stack = np.vstack(list(series.values()))
    enough = np.isfinite(stack).sum(axis=0) >= MIN_STATIONS_ACROSS
    if enough.sum() < MIN_PAIRS:
        out["across"] = {"n": int(enough.sum()), "withheld": f"n<{MIN_PAIRS}"}
    else:
        cols = stack[:, enough]
        spread = np.nanmax(cols, axis=0) - np.nanmin(cols, axis=0)
        out["across"] = {"n": int(enough.sum()), "median_range": _round(np.median(spread)),
                         "p90_range": _round(np.percentile(spread, 90))}
    return out
