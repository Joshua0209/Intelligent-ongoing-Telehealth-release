"""Scores and calibration diagnostics of predictive class distributions (PROTOCOL.md section 5).

Every function takes the ``(n, N_CLASSES)`` probability matrix and the observed class index (``bins.classes_of``). Row
level losses are returned so that a date-block bootstrap can resample them.
"""
from __future__ import annotations

import numpy as np

from . import bins

QUANTILE_LEVELS = (0.05, 0.1, 0.25, 0.5, 0.75, 0.9, 0.95, 0.99)
COVERAGE_LEVELS = (0.5, 0.8, 0.9)
PIT_BINS = 10


def rps_rows(proba: np.ndarray, observed: np.ndarray, thresholds=None) -> np.ndarray:
    """Mean over the thresholds ``K'`` of ``(P(delta >= K') - 1[delta >= K'])^2``, one value per row.

    ``thresholds`` are integer class edges (default: all ``bins.EDGES``). Bounded in [0, 1]; needs no probability floor.
    """
    thresholds = bins.EDGES if thresholds is None else np.asarray(thresholds, dtype=int)
    columns = thresholds - (bins.LOW + 1)
    survive = bins.survival(proba)[:, columns]
    truth = (observed[:, None] >= (thresholds[None, :] - bins.LOW)).astype(float)
    return np.mean((survive - truth) ** 2, axis=1)


def logscore_rows(proba: np.ndarray, observed: np.ndarray, floor: float = bins.PROBABILITY_FLOOR) -> np.ndarray:
    """``-log p'(observed class)`` with the shared floor ``p' = (p + eps) / (1 + n eps)``."""
    adjusted = bins.apply_floor(proba, floor)
    return -np.log(adjusted[np.arange(len(observed)), observed])


def floor_active_share(proba: np.ndarray, observed: np.ndarray, floor: float = bins.PROBABILITY_FLOOR) -> float:
    """Share of rows whose observed class has ``p < eps`` (where the floor changes the log score materially)."""
    return float(np.mean(proba[np.arange(len(observed)), observed] < floor))


def cdf(proba: np.ndarray) -> np.ndarray:
    """``(n, N_CLASSES)`` cumulative distribution over classes (last column is 1 up to rounding)."""
    return np.cumsum(proba, axis=1)


def quantile_classes(proba: np.ndarray, tau: float) -> np.ndarray:
    """Smallest class index whose cumulative probability reaches ``tau``."""
    reached = cdf(proba) >= tau - 1e-12
    return np.argmax(reached, axis=1)


def pinball_rows(proba: np.ndarray, observed: np.ndarray, levels=QUANTILE_LEVELS) -> np.ndarray:
    """``(n, len(levels))`` pinball losses of the class-unit quantiles against the observed class."""
    out = np.empty((len(observed), len(levels)))
    for j, tau in enumerate(levels):
        q = quantile_classes(proba, tau)
        diff = observed - q
        out[:, j] = np.maximum(tau * diff, (tau - 1.0) * diff)
    return out


def pit_values(proba: np.ndarray, observed: np.ndarray, rng: np.random.Generator) -> np.ndarray:
    """Randomised PIT of a discrete forecast: uniform on ``[F(k-1), F(k)]`` for the observed class ``k``."""
    upper = cdf(proba)[np.arange(len(observed)), observed]
    lower = upper - proba[np.arange(len(observed)), observed]
    return lower + rng.random(len(observed)) * (upper - lower)


def pit_histogram(pit: np.ndarray, bins_: int = PIT_BINS) -> dict:
    counts, _ = np.histogram(np.clip(pit, 0.0, 1.0), bins=bins_, range=(0.0, 1.0))
    share = counts / max(1, len(pit))
    return {"share": [float(v) for v in share], "max_abs_deviation": float(np.max(np.abs(share - 1.0 / bins_)))}


def central_coverage(pit: np.ndarray, levels=COVERAGE_LEVELS) -> dict:
    """PIT-based coverage of central intervals; equals the nominal level for a calibrated forecast."""
    return {f"{level:.2f}": float(np.mean((pit >= (1 - level) / 2) & (pit <= (1 + level) / 2))) for level in levels}


def mean_and_sd(proba: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Predictive mean and standard deviation in class units (censored end classes carry their end value)."""
    values = np.arange(bins.N_CLASSES, dtype=float) + bins.LOW
    mean = proba @ values
    return mean, np.sqrt(np.maximum(proba @ values**2 - mean**2, 0.0))


def interval_width(proba: np.ndarray, level: float = 0.8) -> np.ndarray:
    """Width of the central ``level`` interval in classes (``q_{(1+level)/2} - q_{(1-level)/2}``)."""
    return (quantile_classes(proba, (1 + level) / 2) - quantile_classes(proba, (1 - level) / 2)).astype(float)


def tercile_cuts(spread: np.ndarray) -> np.ndarray:
    """Cut points of the predictive-spread terciles (taken from validation and applied to test)."""
    return np.quantile(spread, [1 / 3, 2 / 3])


def tercile_of(spread: np.ndarray, cuts: np.ndarray) -> np.ndarray:
    """0 / 1 / 2 for narrow / medium / wide predictive spread."""
    return np.searchsorted(cuts, spread, side="right")


def calibration_by_spread(proba: np.ndarray, observed: np.ndarray, persons: np.ndarray, cuts: np.ndarray,
                          rng: np.random.Generator, minimum_contributors: int = 10) -> dict:
    """80% PIT coverage and mean realised absolute class error per predictive-spread tercile (>= 10 people per cell)."""
    _, spread = mean_and_sd(proba)
    group = tercile_of(spread, cuts)
    pit = pit_values(proba, observed, rng)
    mean, _ = mean_and_sd(proba)
    out = {}
    for g, name in enumerate(("narrow", "medium", "wide")):
        rows = group == g
        if len(np.unique(persons[rows])) < minimum_contributors:
            out[name] = {"suppressed": True}
            continue
        out[name] = {"rows": int(rows.sum()), "coverage_0.80": float(np.mean((pit[rows] >= 0.1) & (pit[rows] <= 0.9))),
                     "mean_predicted_sd": float(spread[rows].mean()),
                     "mean_abs_error": float(np.mean(np.abs(observed[rows] + bins.LOW - mean[rows])))}
    return out
