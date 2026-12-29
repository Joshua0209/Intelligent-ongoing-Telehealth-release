"""Paired date-block bootstrap for row-level losses (RPS, log score) and event-probability comparisons.

Resamples are the 28-day date blocks of Wave 8 (all persons together); every model is evaluated on the same resamples,
so differences are paired. Event Brier / onset AUROC comparisons reuse ``rhr_common.inference.Evaluator``.
"""
from __future__ import annotations

import numpy as np
import pandas as pd
from rhr_common import inference
from rhr_common import onset as on

add_holm = inference.add_holm
holm = inference.holm


class RowLossBootstrap:
    """Weighted block bootstrap of the mean of a row-level loss on fixed rows (lower is better)."""

    def __init__(self, dates, origin: pd.Timestamp):
        self.block = on.block_ids(dates, origin)
        self.blocks = int(self.block.max()) + 1
        self.sizes = np.bincount(self.block, minlength=self.blocks).astype(float)
        self._resamples: list = []

    def counts(self, repetitions: int, rng) -> np.ndarray:
        counts = inference.block_counts(self.blocks, repetitions, rng)
        self._resamples.append(counts)
        return counts

    def draws(self, loss, counts: np.ndarray) -> np.ndarray:
        by_block = np.bincount(self.block, weights=np.asarray(loss, dtype=float), minlength=self.blocks)
        return counts @ by_block / (counts @ self.sizes)

    def interval(self, loss, counts: np.ndarray) -> list[float]:
        return on.interval(self.draws(loss, counts))

    def compare(self, loss_a, loss_b, counts: np.ndarray) -> dict:
        """``mean(loss_a) - mean(loss_b)``; negative favours ``a``."""
        a, b = np.asarray(loss_a, dtype=float), np.asarray(loss_b, dtype=float)
        draws = self.draws(a, counts) - self.draws(b, counts)
        estimate = float(a.mean() - b.mean())
        reference = float(b.mean())
        return {"delta": estimate, "ci95_date_block": on.interval(draws), "p": on.two_sided_p(draws),
                "favourable": bool(estimate < 0), "reps": int(len(draws)),
                "relative": float(estimate / reference) if reference > 0 else None,
                "small_effect": bool(reference > 0 and abs(estimate / reference) < 0.005)}


def event_evaluator(task: str, y, dates, origin: pd.Timestamp) -> inference.Evaluator:
    """Brier (task ``all``) or AUROC (task ``onset``) evaluator on fixed rows."""
    return inference.Evaluator(task, y, dates, origin)
