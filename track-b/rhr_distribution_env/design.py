"""Frozen values of Wave 14 (PROTOCOL.md); tests shrink the ``Settings`` they pass, runs never do."""
from __future__ import annotations

from rhr_distribution import design as wave12

SEED = 20261223
SPLITS = wave12.SPLITS
SPLIT_NAMES = wave12.SPLIT_NAMES
MINIMUM_CONTRIBUTORS = wave12.MINIMUM_CONTRIBUTORS
Settings = wave12.Settings

# PROTOCOL.md 3: feature sets as feature families of ``panels.families``
FEATURE_SETS = {
    "A0": ("S", "G"),
    "A1": ("S", "G", "E"),
    "A2": ("S", "G", "Ep1092"),
    "A3": ("S", "G", "Ep1456"),
    "A4": ("S", "G", "Ep1820"),
    "A5": ("S", "G", "E", "EO"),             # oracle: `t+1` environment, an upper bound that is never deployable
    "B0": ("S", "G", "Gp", "V", "C", "X"),   # Wave 8 F4
    "B1": ("S", "G", "Gp", "V", "C", "X", "E"),
}
BASE, REAL, ORACLE = "A0", "A1", "A5"
PLACEBOS = ("A2", "A3", "A4")
F4_BASE, F4_REAL = "B0", "B1"
D1_SETS = tuple(FEATURE_SETS)
D0_SETS = (BASE, REAL, *PLACEBOS)             # direct binary models, aligned with Wave 8
FIXED_HP_SETS = (REAL, *PLACEBOS)             # refit with the hyper-parameters selected for the base
SEEDS = (0, 1, 2, 3, 4)                       # LightGBM random_state; 0 is the Wave 12 setting
SEED_SETS = (BASE, REAL)
ORACLE_FAMILIES = ("EO",)

# PROTOCOL.md 3: D4 variants (location columns, scale columns) as keys of ``FEATURE_SETS``
D4_VARIANTS = {"mu0_sigma0": (BASE, BASE), "mu1_sigma0": (REAL, BASE), "mu0_sigma1": (BASE, REAL),
               "mu1_sigma1": (REAL, REAL)}
D4_BASE = "mu0_sigma0"

# PROTOCOL.md 5
RELEVANT_RELATIVE_GAIN = 0.01                 # delta: a relative RPS gain of 1% is the smallest effect of interest
MDE_FACTOR = 2.8                              # z(0.975) + z(0.80)
EVENTS_PRIMARY = (3, 5)                       # onset AUROC primary tests
SEASON_MONTHS = (6, 7, 8, 9)
HOLM_SIZE = 3


def fixed_hp_name(name: str) -> str:
    return f"{name}~fixed"


def seeded_name(name: str, seed: int) -> str:
    return name if seed == 0 else f"{name}#s{seed}"
