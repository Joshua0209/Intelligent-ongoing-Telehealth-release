"""The pre-registered reading rules of PROTOCOL.md section 5 as functions of aggregate bootstrap results."""
from __future__ import annotations

import numpy as np
from rhr_common import onset as on

from . import design

VERDICTS = ("helps", "not_attributed_to_environment", "worse", "not_detected", "placebo_missing")
OVERALL = ("detected_gain", "gain_not_attributed_to_environment", "worse", "no_practical_gain", "inconclusive")


def relative_draws(bootstrap, loss_a, loss_b, counts: np.ndarray) -> np.ndarray:
    """``(RPS_a - RPS_b) / RPS_b`` on every resample; negative means ``a`` (the environment model) is better."""
    a, b = bootstrap.draws(loss_a, counts), bootstrap.draws(loss_b, counts)
    return (a - b) / b


def effect_size(bootstrap, loss_a, loss_b, counts: np.ndarray, delta: float = design.RELEVANT_RELATIVE_GAIN) -> dict:
    """Relative RPS change with its date-block interval, the minimum detectable effect and the 1% criterion.

    ``excludes_practical_gain`` holds when the lower bound of the 95% interval is above ``-delta`` (the data rule out a
    relative improvement of ``delta`` or more); it is an effect-size statement, not a hypothesis test.
    """
    draws = relative_draws(bootstrap, loss_a, loss_b, counts)
    a, b = float(np.mean(loss_a)), float(np.mean(loss_b))
    interval = on.interval(draws)
    se = float(np.std(draws, ddof=1))
    return {"relative": (a - b) / b, "ci95_relative": interval, "se_relative": se,
            "mde_relative": design.MDE_FACTOR * se, "delta": float(delta),
            "excludes_practical_gain": bool(interval[0] > -delta), "reps": int(len(draws))}


def verdict(cell: dict, placebo_deltas: list[float], higher_is_better: bool, placebos: int = len(design.PLACEBOS)) -> str:
    """Environment reading of one primary comparison (real environment against the base), Holm-adjusted.

    ``placebo_deltas`` are ``real - placebo`` point estimates of the same metric; the real environment must beat all of
    them (``< 0`` for a loss, ``> 0`` for AUROC) before a significant gain is attributed to the environment.
    """
    if not cell.get("significant"):
        return "not_detected"
    if not cell["favourable"]:
        return "worse"
    if len(placebo_deltas) != placebos:
        return "placebo_missing"
    better = [d > 0 if higher_is_better else d < 0 for d in placebo_deltas]
    return "helps" if all(better) else "not_attributed_to_environment"


def overall(rps_verdict: str, effect: dict) -> str:
    """One label for the RPS question (Q1 and Q2 together)."""
    if rps_verdict == "helps":
        return "detected_gain"
    if rps_verdict in ("not_attributed_to_environment", "placebo_missing"):
        return "gain_not_attributed_to_environment"
    if rps_verdict == "worse":
        return "worse"
    return "no_practical_gain" if effect["excludes_practical_gain"] else "inconclusive"


def seed_floor(rps_by_seed: dict) -> dict:
    """Spread of the test RPS of one feature set over the LightGBM seeds (fitting noise, not sampling noise)."""
    values = np.array([v for _, v in sorted(rps_by_seed.items())], dtype=float)
    return {"seeds": sorted(int(s) for s in rps_by_seed), "mean": float(values.mean()), "min": float(values.min()),
            "max": float(values.max()), "range": float(values.max() - values.min())}


def within_seed_noise(delta_rps: float, base_floor: dict) -> bool:
    """True when the RPS difference is smaller than the base model's own seed-to-seed range."""
    return bool(abs(delta_rps) < base_floor["range"])
