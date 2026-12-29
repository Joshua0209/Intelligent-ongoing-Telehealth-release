"""Synthetic worlds with a known conditional distribution of the next-day deviation (no restricted data).

``delta = RHR_{t+1} - b_t`` with ``RHR_{t+1} = round(b_t + mu + sigma * eps)``; ``eps`` is a standardised gamma(4) shock
(right-skewed, mean 0, sd 1), ``mu = -0.6 * dev0 + 0.4 * f1`` and ``sigma = scale`` (heteroscedastic through ``f2``).
``oracle_proba`` is the exact class distribution of this world, ``normal_proba`` a (wrong) symmetric alternative.
"""
from __future__ import annotations

import numpy as np
import pandas as pd
from scipy import stats

from . import bins

SHAPE = 4.0


def true_cdf(z) -> np.ndarray:
    """CDF of ``(gamma(SHAPE) - SHAPE) / sqrt(SHAPE)`` evaluated at ``z``."""
    return stats.gamma.cdf(np.asarray(z) * np.sqrt(SHAPE) + SHAPE, SHAPE)


def world(n_persons: int = 30, days: int = 260, seed: int = 0, start: str = "2021-01-01") -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    dates = pd.date_range(start, periods=days, freq="D")
    rows = []
    for person in range(n_persons):
        baseline = rng.integers(52, 78, size=days) + rng.integers(0, 2, size=days) * 0.5
        rows.append(pd.DataFrame({"participant_id": f"p{person:02d}", "date": dates, "baseline": baseline}))
    frame = pd.concat(rows, ignore_index=True)
    n = len(frame)
    frame["dev0"] = rng.normal(0.0, 2.0, n)
    frame["f1"] = rng.normal(0.0, 1.0, n)
    frame["f2"] = rng.normal(0.0, 1.0, n)
    frame["noise"] = rng.normal(0.0, 1.0, n)
    frame["scale"] = np.clip(1.6 * np.exp(0.45 * frame["f2"]), 1.0, None)
    frame["mu"] = -0.6 * frame["dev0"] + 0.4 * frame["f1"]
    shock = (rng.gamma(SHAPE, 1.0, n) - SHAPE) / np.sqrt(SHAPE)
    frame["rhr_next"] = np.round(frame["baseline"] + frame["mu"] + frame["scale"] * shock)
    frame["delta"] = frame["rhr_next"] - frame["baseline"]
    return frame


def oracle_proba(frame: pd.DataFrame) -> np.ndarray:
    """Exact class probabilities of ``world``: ``G`` is the true shock CDF evaluated at the class edges."""
    x = bins.edge_points(bins.ceil_offset(frame["baseline"]))
    z = (x - frame["mu"].to_numpy()[:, None]) / frame["scale"].to_numpy()[:, None]
    return bins.proba_from_edge_cdf(true_cdf(z))


def normal_proba(frame: pd.DataFrame, sd_factor: float = 1.0) -> np.ndarray:
    """A symmetric normal forecast with the true mean and ``sd_factor`` times the true sd."""
    x = bins.edge_points(bins.ceil_offset(frame["baseline"]))
    z = (x - frame["mu"].to_numpy()[:, None]) / (sd_factor * frame["scale"].to_numpy()[:, None])
    return bins.proba_from_edge_cdf(stats.norm.cdf(z))


def with_splits(frame: pd.DataFrame, train_end: str, validation_end: str) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """Chronological split of a world by date (no gap days: labels are independent draws in this world)."""
    dates = frame["date"]
    train = frame[dates <= pd.Timestamp(train_end)].reset_index(drop=True)
    validation = frame[(dates > pd.Timestamp(train_end)) & (dates <= pd.Timestamp(validation_end))].reset_index(drop=True)
    test = frame[dates > pd.Timestamp(validation_end)].reset_index(drop=True)
    return train, validation, test
