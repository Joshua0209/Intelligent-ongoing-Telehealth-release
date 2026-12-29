"""Fixed 1 bpm classes of the next-day deviation ``delta`` (PROTOCOL.md sections 2 and 4.3).

``k = floor(delta)`` clipped to ``[LOW, HIGH]`` (20 classes, censored at both ends). Because ``RHR_{t+1}`` is an integer,
``k = RHR_{t+1} - ceil(b_t)``; with ``c_t = ceil(b_t) - b_t`` (0 or 0.5) the deviation of class ``k`` is exactly
``k + c_t``. A continuous predictive CDF ``F`` of ``delta`` is discretised on that grid: the lower edge of class ``k`` is
``k + c_t - 0.5`` (the latent value is rounded to the integer RHR), so ``P(delta >= K) = 1 - F(K + c_t - 0.5)``.
"""
from __future__ import annotations

import numpy as np

LOW, HIGH = -10, 9
N_CLASSES = HIGH - LOW + 1
EVENT_THRESHOLDS = (3, 5, 7)
# interior class edges (lower edge of class LOW+1 .. HIGH): thresholds K' at which P(delta >= K') is exact
EDGES = np.arange(LOW + 1, HIGH + 1)
PROBABILITY_FLOOR = 1e-4


def classes_of(delta) -> np.ndarray:
    """Class index (0 .. N_CLASSES-1) of ``floor(delta)`` clipped to ``[LOW, HIGH]``."""
    return np.clip(np.floor(np.asarray(delta, dtype=float)), LOW, HIGH).astype(int) - LOW


def class_value(index) -> np.ndarray:
    """``floor(delta)`` of a class index (the censored end classes carry the end value)."""
    return np.asarray(index, dtype=int) + LOW


def ceil_offset(baseline) -> np.ndarray:
    """``c_t = ceil(b_t) - b_t``; ``b_t`` is a median of integers, hence a multiple of 0.5."""
    baseline = np.asarray(baseline, dtype=float)
    return np.ceil(baseline) - baseline


def survival(proba: np.ndarray) -> np.ndarray:
    """``(n, N_CLASSES - 1)`` matrix of ``P(delta >= K')`` for ``K' = LOW+1 .. HIGH`` (columns follow ``EDGES``)."""
    upper = np.cumsum(proba[:, ::-1], axis=1)[:, ::-1]
    return upper[:, 1:]


def proba_from_survival(survive: np.ndarray) -> np.ndarray:
    """Class probabilities from ``P(delta >= K')`` at ``EDGES`` (clipped to [0, 1] and made non-increasing)."""
    s = np.minimum.accumulate(np.clip(np.asarray(survive, dtype=float), 0.0, 1.0), axis=1)
    padded = np.column_stack([np.ones(len(s)), s, np.zeros(len(s))])
    return -np.diff(padded, axis=1)


def exceed(proba: np.ndarray, k: int) -> np.ndarray:
    """``P(delta >= k)`` for an integer ``LOW < k <= HIGH``."""
    if not LOW < k <= HIGH:
        raise ValueError(f"threshold {k} is not a class edge in ({LOW}, {HIGH}]")
    return proba[:, k - LOW:].sum(axis=1)


def edge_points(offset) -> np.ndarray:
    """``(n, N_CLASSES - 1)`` deviations ``K' + c_t - 0.5`` at which a continuous CDF gives the class edges."""
    return EDGES[None, :] + np.asarray(offset, dtype=float)[:, None] - 0.5


def proba_from_edge_cdf(cdf_at_edges: np.ndarray) -> np.ndarray:
    """Class probabilities from the CDF at ``edge_points`` (monotone-fixed and clipped to [0, 1]); ends absorb the rest."""
    cdf = np.clip(np.maximum.accumulate(np.asarray(cdf_at_edges, dtype=float), axis=1), 0.0, 1.0)
    padded = np.column_stack([np.zeros(len(cdf)), cdf, np.ones(len(cdf))])
    return np.diff(padded, axis=1)


def check_proba(proba: np.ndarray, tolerance: float = 1e-6) -> None:
    """Raise if a model output is not a finite, non-negative probability vector summing to one."""
    if proba.ndim != 2 or proba.shape[1] != N_CLASSES:
        raise ValueError(f"expected (n, {N_CLASSES}) probabilities, got {proba.shape}")
    if not np.isfinite(proba).all() or (proba < -tolerance).any():
        raise ValueError("probabilities are not finite and non-negative")
    if not np.allclose(proba.sum(axis=1), 1.0, atol=tolerance):
        raise ValueError("probabilities do not sum to one")


def apply_floor(proba: np.ndarray, floor: float = PROBABILITY_FLOOR) -> np.ndarray:
    """Scoring convention shared by every model: ``(p + eps) / (1 + n eps)``; not part of any model."""
    return (proba + floor) / (1.0 + proba.shape[1] * floor)
