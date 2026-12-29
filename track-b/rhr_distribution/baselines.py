"""Reference distributions B0 and B1 (PROTOCOL.md section 4.2). B2 lives in ``locscale``.

B0 is the pooled training histogram. B1 is the person's own histogram of *already known* labels over the last ``W``
calendar days, shrunk towards B0 with Dirichlet-type weight ``m`` (no uniform pseudocount).
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from . import bins

WINDOWS = (90, 180)
SHRINKAGE = (5.0, 20.0, 80.0)


def pooled_histogram(observed: np.ndarray) -> np.ndarray:
    """Class frequencies of the observed training classes (zero where a class never occurs)."""
    counts = np.bincount(observed, minlength=bins.N_CLASSES).astype(float)
    if counts.sum() == 0:
        raise ValueError("no training labels")
    return counts / counts.sum()


def known_label_counts(persons, dates, observed, window: int) -> np.ndarray:
    """``(n, N_CLASSES)`` counts of each row's person's labels that are already known when the row's origin is reached.

    The label of origin ``s`` (``RHR_{s+1}``) is known at origin ``t`` iff ``s <= t - 1``, so the counts cover origins
    dated ``[t - window, t - 1]``. Rows may be in any order and need not be daily.
    """
    persons = np.asarray(persons)
    days = (pd.to_datetime(pd.Series(dates)) - pd.Timestamp("2000-01-01")).dt.days.to_numpy()
    counts = np.zeros((len(persons), bins.N_CLASSES))
    for person in pd.unique(persons):
        rows = np.flatnonzero(persons == person)
        d = days[rows] - days[rows].min()
        grid = np.zeros((int(d.max()) + 2, bins.N_CLASSES))
        np.add.at(grid, (d, observed[rows]), 1.0)
        prefix = np.vstack([np.zeros((1, bins.N_CLASSES)), np.cumsum(grid, axis=0)])   # prefix[j] = days < j
        counts[rows] = prefix[d] - prefix[np.maximum(d - window, 0)]
    return counts


def shrunk(counts: np.ndarray, pooled: np.ndarray, weight: float) -> np.ndarray:
    """``(n_c + m * p0_c) / (N + m)`` row-wise."""
    total = counts.sum(axis=1, keepdims=True)
    return (counts + weight * pooled[None, :]) / (total + weight)
