"""Synthetic worlds with a planted environment effect on the next-day deviation (no restricted data).

Same generator as ``rhr_distribution.synthetic`` (right-skewed standardised gamma shock, ``mu = -0.6 dev0 + 0.4 f1``,
heteroscedastic through ``f2``), plus a latent environment ``z`` that can act on the location (``loc``), on the scale
(``scale_effect``), as an upward shift only on extreme days (``tail``, ``z > 1``) and, for the oracle only, a next-day
variable ``o`` (``oracle``). The real environment columns ``e_*`` measure ``z`` with noise; the placebo columns ``ep*``
are independent of everything, and ``eo_a`` is ``o``.
"""
from __future__ import annotations

import numpy as np
import pandas as pd
from rhr_common import panels
from rhr_distribution import design as wave12
from rhr_distribution import study as wave12_study
from rhr_distribution import synthetic as wave12_synthetic

FAMILIES = {"S": ["dev0", "scale"], "G": ["f1", "f2", "noise"], "Gp": ["gp_a"], "V": ["v_a"], "C": ["c_a"], "X": ["x_a"],
            "E": ["e_a", "e_b"], "Ep1092": ["ep1092_a", "ep1092_b"], "Ep1456": ["ep1456_a", "ep1456_b"],
            "Ep1820": ["ep1820_a", "ep1820_b"], "EO": ["eo_a"]}


def world(n_persons: int = 40, days: int = 700, seed: int = 0, start: str = "2022-06-01", loc: float = 0.0,
          scale_effect: float = 0.0, tail: float = 0.0, oracle: float = 0.0) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    dates = pd.date_range(start, periods=days, freq="D")
    rows = []
    for person in range(n_persons):
        baseline = rng.integers(52, 78, size=days) + rng.integers(0, 2, size=days) * 0.5
        rows.append(pd.DataFrame({"participant_id": f"p{person:02d}", "date": dates, "baseline": baseline}))
    frame = pd.concat(rows, ignore_index=True)
    n = len(frame)
    frame["dev0"] = rng.normal(0.0, 2.0, n)
    for name in ("f1", "f2", "noise", "gp_a", "v_a", "c_a", "x_a"):
        frame[name] = rng.normal(0.0, 1.0, n)
    z, o = rng.normal(0.0, 1.0, n), rng.normal(0.0, 1.0, n)
    frame["e_a"], frame["e_b"] = z + 0.3 * rng.normal(0.0, 1.0, n), rng.normal(0.0, 1.0, n)
    frame["eo_a"] = o
    for placebo in ("ep1092", "ep1456", "ep1820"):
        frame[f"{placebo}_a"], frame[f"{placebo}_b"] = rng.normal(0.0, 1.0, n), rng.normal(0.0, 1.0, n)
    frame["scale"] = np.clip(1.6 * np.exp(0.45 * frame["f2"]), 1.0, None)             # what a model sees (no environment)
    true_scale = np.clip(1.6 * np.exp(0.45 * frame["f2"] + scale_effect * z), 1.0, None)
    frame["mu"] = -0.6 * frame["dev0"] + 0.4 * frame["f1"] + loc * z + tail * (z > 1.0) + oracle * o
    shock = (rng.gamma(wave12_synthetic.SHAPE, 1.0, n) - wave12_synthetic.SHAPE) / np.sqrt(wave12_synthetic.SHAPE)
    frame["rhr_next"] = np.round(frame["baseline"] + frame["mu"] + true_scale * shock)
    frame["delta"] = frame["rhr_next"] - frame["baseline"]
    return frame


def loaded(seed: int = 0, check=lambda: None, **effects) -> wave12_study.Loaded:
    """A ``Loaded`` panel on the Wave 12 split (rows outside every split are dropped), with the families of ``FAMILIES``."""
    frame = world(seed=seed, **effects)
    frame["split"] = panels.assign_split(frame["date"], wave12.SPLITS)
    frame = frame[frame["split"].notna()].reset_index(drop=True)
    return wave12_study.Loaded(frame, {k: list(v) for k, v in FAMILIES.items()}, check)
