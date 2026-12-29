"""Onset events and their metrics: at-risk origins, AUROC, operating points and person-level summaries."""
from __future__ import annotations

import numpy as np
import pandas as pd
from scipy.stats import rankdata

THRESHOLDS = (3, 5)
MINIMUM_CONTRIBUTORS = 10
BLOCK_DAYS = 28

FPR_TARGETS = {"fpr10": 0.10, "fpr05": 0.05}
PERSON_MIN_ONSETS, PERSON_MIN_OTHERS = 10, 30
YEAR_MIN_ONSETS = 30


def at_risk(panel: pd.DataFrame, k: int, strict: bool = False) -> np.ndarray:
    """Origins whose RHR is not yet elevated today (``dev0 < k``); strict also needs ``dev1 < k``."""
    mask = panel["dev0"].notna() & (panel["dev0"] < k)
    if strict:
        mask &= panel["dev1"].notna() & (panel["dev1"] < k)
    return mask.to_numpy()


def auroc(y, score) -> float:
    y, score = np.asarray(y), np.asarray(score, dtype=float)
    n1 = int(y.sum())
    n0 = len(y) - n1
    if n1 == 0 or n0 == 0:
        return float("nan")
    ranks = rankdata(score)
    return float((ranks[y == 1].sum() - n1 * (n1 + 1) / 2) / (n1 * n0))


def lift_top(y, score, share: float = 0.10) -> float:
    y = np.asarray(y)
    if y.mean() == 0:
        return float("nan")
    count = max(1, int(round(share * len(y))))
    top = np.argsort(-np.asarray(score, dtype=float), kind="stable")[:count]
    return float(y[top].mean() / y.mean())


def operating_point(validation_scores, validation_y, test_scores, test_y, fpr: float) -> dict:
    """Threshold from validation non-onset origins (never from test), applied to test."""
    negatives = np.asarray(validation_scores)[np.asarray(validation_y) == 0]
    threshold = float(np.quantile(negatives, 1.0 - fpr))
    alert = np.asarray(test_scores) >= threshold
    y = np.asarray(test_y)
    caught, alarms = int((alert & (y == 1)).sum()), int(alert.sum())
    base = float(y.mean())
    precision = caught / alarms if alarms else None
    return {"target_fpr": fpr, "recall": caught / max(1, int(y.sum())),
            "realised_fpr": float((alert & (y == 0)).sum() / max(1, int((y == 0).sum()))),
            "precision": precision, "lift": None if precision is None or base == 0 else precision / base,
            "alerts_per_100_days": 100.0 * alarms / len(y), "onsets_per_100_days": 100.0 * base}


def block_ids(dates, origin) -> np.ndarray:
    days = (pd.to_datetime(pd.Series(dates)) - origin).dt.days // BLOCK_DAYS
    return pd.factorize(days.to_numpy())[0]


def interval(draws) -> list[float]:
    return [float(v) for v in np.percentile(draws, [2.5, 97.5])]


def two_sided_p(draws, null: float = 0.0) -> float:
    floor = 2.0 / (len(draws) + 1)
    return float(max(floor, 2.0 * min(np.mean(draws <= null), np.mean(draws >= null))))


def person_auroc(y, score, person) -> dict | None:
    """AUROC per person with enough onsets and non-onsets; aggregate only, >= 10 people."""
    values = []
    frame = pd.DataFrame({"y": np.asarray(y), "s": np.asarray(score, dtype=float), "p": np.asarray(person)})
    for _, g in frame.groupby("p"):
        n1 = int(g["y"].sum())
        if n1 >= PERSON_MIN_ONSETS and len(g) - n1 >= PERSON_MIN_OTHERS:
            values.append(auroc(g["y"], g["s"]))
    if len(values) < MINIMUM_CONTRIBUTORS:
        return {"suppressed": True, "reason": f"fewer than {MINIMUM_CONTRIBUTORS} eligible people"}
    values = np.asarray(values)
    return {"persons": int(len(values)), "p10_p50_p90": [float(v) for v in np.percentile(values, [10, 50, 90])],
            "share_above_chance": float(np.mean(values > 0.5))}


def yearly_auroc(y, score, person, dates) -> dict:
    frame = pd.DataFrame({"y": np.asarray(y), "s": np.asarray(score, dtype=float), "p": np.asarray(person),
                          "year": pd.to_datetime(pd.Series(dates)).dt.year.to_numpy()})
    out = {}
    for year, g in frame.groupby("year"):
        if g["p"].nunique() < MINIMUM_CONTRIBUTORS or int(g["y"].sum()) < YEAR_MIN_ONSETS:
            out[int(year)] = {"suppressed": True}
        else:
            out[int(year)] = {"auroc": auroc(g["y"], g["s"]), "persons": int(g["p"].nunique())}
    return out
