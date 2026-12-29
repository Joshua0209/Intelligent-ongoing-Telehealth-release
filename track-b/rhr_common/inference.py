"""Block bootstrap, Holm adjustment, weighted AUROC and the paired evaluator shared by the forecast studies."""
from __future__ import annotations

import numpy as np
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import average_precision_score

from rhr_common.learners import EPS
from rhr_common.onset import (
    FPR_TARGETS,
    auroc,
    block_ids,
    interval,
    lift_top,
    operating_point,
    person_auroc,
    two_sided_p,
    yearly_auroc,
)

CHUNK = 64


def block_counts(block_count: int, repetitions: int, rng) -> np.ndarray:
    """``(repetitions, block_count)`` multiplicities of a with-replacement resample of date blocks."""
    counts = np.zeros((repetitions, block_count))
    for i in range(repetitions):
        counts[i] = np.bincount(rng.integers(0, block_count, block_count), minlength=block_count)
    return counts


class WeightedAuroc:
    """AUROC under row weights (resample multiplicities); equals ``onset.auroc`` on the expanded sample."""

    def __init__(self, y, score):
        y, score = np.asarray(y), np.asarray(score, dtype=float)
        self.order = np.argsort(score, kind="stable")
        s = score[self.order]
        self.starts = np.flatnonzero(np.r_[True, s[1:] != s[:-1]])
        yo = y[self.order]
        self.pos, self.neg = (yo == 1).astype(float), (yo != 1).astype(float)

    def draws(self, weights: np.ndarray) -> np.ndarray:
        w = weights[:, self.order]
        wp = np.add.reduceat(w * self.pos, self.starts, axis=1)
        wn = np.add.reduceat(w * self.neg, self.starts, axis=1)
        below = np.cumsum(wn, axis=1) - wn
        numerator = (wp * (below + 0.5 * wn)).sum(axis=1)
        denominator = wp.sum(axis=1) * wn.sum(axis=1)
        with np.errstate(invalid="ignore", divide="ignore"):
            return np.where(denominator > 0, numerator / denominator, np.nan)


class Evaluator:
    """Primary metric of one task on fixed test rows: AUROC (onset) or Brier score (all), with block draws."""

    def __init__(self, task: str, y, dates, origin):
        self.task = task
        self.y = np.asarray(y).astype(int)
        self.block = block_ids(dates, origin)
        self.blocks = int(self.block.max()) + 1
        self.block_sizes = np.bincount(self.block, minlength=self.blocks).astype(float)
        self.higher_is_better = task == "onset"
        self._cache: dict = {}
        self._resamples: list = []                # keeps resample sets alive so their ids stay unique cache keys

    def counts(self, repetitions: int, rng) -> np.ndarray:
        counts = block_counts(self.blocks, repetitions, rng)
        self._resamples.append(counts)
        return counts

    def point(self, score) -> float:
        score = np.asarray(score, dtype=float)
        return auroc(self.y, score) if self.task == "onset" else float(np.mean((score - self.y) ** 2))

    def draws(self, score, counts: np.ndarray, cache_key=None) -> np.ndarray:
        """Metric on every resample; ``cache_key`` memoises per (model, resample set)."""
        key = None if cache_key is None else (cache_key, id(counts))
        if key is not None and key in self._cache:
            return self._cache[key]
        score = np.asarray(score, dtype=float)
        if self.task == "all":
            by_block = np.bincount(self.block, weights=(score - self.y) ** 2, minlength=self.blocks)
            out = counts @ by_block / (counts @ self.block_sizes)
        else:
            helper = WeightedAuroc(self.y, score)
            out = np.concatenate([helper.draws(counts[i:i + CHUNK][:, self.block]) for i in range(0, len(counts), CHUNK)])
        if key is not None:
            self._cache[key] = out
        return out

    def compare(self, score_a, score_b, counts: np.ndarray, keys=(None, None)) -> dict:
        """metric(a) - metric(b) (AUROC: positive favours a; Brier: negative favours a), with CI, p and relative Brier."""
        draws = self.draws(score_a, counts, keys[0]) - self.draws(score_b, counts, keys[1])
        draws = draws[np.isfinite(draws)]
        estimate = self.point(score_a) - self.point(score_b)
        out = {"delta": float(estimate), "ci95_date_block": interval(draws), "p": two_sided_p(draws),
               "favourable": bool(estimate > 0 if self.higher_is_better else estimate < 0),
               "reps": int(len(draws))}
        if self.task == "all":
            reference = self.point(score_b)
            out["relative_brier"] = float(estimate / reference) if reference > 0 else None
            out["small_effect"] = bool(reference > 0 and abs(estimate / reference) < 0.005)
        return out


def holm(p_values) -> list[float]:
    p_values = list(p_values)
    order = np.argsort(p_values)
    out, running = np.empty(len(p_values)), 0.0
    for rank, i in enumerate(order):
        running = max(running, min(1.0, (len(p_values) - rank) * p_values[i]))
        out[i] = running
    return [float(v) for v in out]


def add_holm(family: dict) -> dict:
    """Add ``p_holm``, ``significant`` (Holm p < 0.05) and ``improves`` (also favourable direction) to ``compare`` results."""
    adjusted = holm([v["p"] for v in family.values()])
    for (_, value), p_holm in zip(family.items(), adjusted):
        value["p_holm"] = p_holm
        value["significant"] = bool(p_holm < 0.05)
        value["improves"] = bool(p_holm < 0.05 and value["favourable"])
    return family


# ----------------------------------------------------------------------------------------------- model summaries
def logloss(y, p) -> float:
    p = np.clip(np.asarray(p, dtype=float), EPS, 1 - EPS)
    y = np.asarray(y, dtype=float)
    return float(-np.mean(y * np.log(p) + (1 - y) * np.log(1 - p)))


def calibration(y, p) -> dict:
    """Logistic recalibration of the outcome on the logit of the forecast: slope 1 / intercept 0 is perfect."""
    p = np.clip(np.asarray(p, dtype=float), EPS, 1 - EPS)
    y = np.asarray(y)
    if y.min() == y.max():
        return {"slope": None, "intercept": None}
    z = np.log(p / (1 - p))[:, None]
    model = LogisticRegression(C=1e6, max_iter=1000).fit(z, y)
    return {"slope": float(model.coef_[0][0]), "intercept": float(model.intercept_[0])}


def summary(task: str, y, score, persons, dates, base_rate: float, *, probability: bool = True, detail: bool = False) -> dict:
    """Aggregate metrics of one score on the test rows; ``detail`` adds per-person and per-year AUROC."""
    y, score = np.asarray(y).astype(int), np.asarray(score, dtype=float)
    out = {"n": int(len(y)), "event_rate": float(y.mean()), "auroc": auroc(y, score),
           "auprc": float(average_precision_score(y, score)), "lift_top10": lift_top(y, score)}
    if probability:
        brier = float(np.mean((score - y) ** 2))
        reference = float(np.mean((base_rate - y) ** 2))
        out.update({"brier": brier, "brier_skill": float(1 - brier / reference) if reference > 0 else None,
                    "log_loss": logloss(y, score)})
        if task == "all":
            out["calibration"] = calibration(y, score)
    if detail:
        out["per_person"] = person_auroc(y, score, persons)
        out["per_year"] = yearly_auroc(y, score, persons, dates)
    return out


def operating_points(validation_score, validation_y, test_score, test_y) -> dict:
    return {label: operating_point(validation_score, validation_y, test_score, test_y, fpr)
            for label, fpr in FPR_TARGETS.items()}
