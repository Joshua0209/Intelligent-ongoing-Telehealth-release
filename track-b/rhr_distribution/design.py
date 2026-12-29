"""Frozen values of Wave 12 (PROTOCOL.md); tests shrink them, runs never do."""
from __future__ import annotations

from dataclasses import dataclass

from . import baselines, locscale, scoring

SEED = 20261221
SPLITS = {"train": ("2020-05-28", "2022-12-30"), "validation": ("2023-01-01", "2023-06-29"),
          "test": ("2023-07-01", "2024-09-16")}
SPLIT_NAMES = tuple(SPLITS)
MINIMUM_CONTRIBUTORS = 10
MINIMUM_EVENTS = 150                      # test events AND non-events needed to keep a threshold
RPS_CANDIDATE_THRESHOLDS = tuple(range(-3, 10))        # K' in {-3, ..., 9}; the retained subset is fixed by `gate`
# primary feature set (PROTOCOL.md 4.1) and the descriptive F4 sensitivity (Wave 8 ladder rung without environment)
FEATURE_SETS = {"primary": ("S", "G"), "F4": ("S", "G", "Gp", "V", "C", "X")}
FORMS = ("D1", "D2a", "D2b", "D3", "D4")  # candidates for D_best
BASELINES = ("B0", "B1", "B2")


@dataclass(frozen=True)
class Settings:
    seed: int = SEED
    features: str = "primary"               # key of FEATURE_SETS
    # windows of the sg-v1 features (the personal baseline and the behavior baseline); the defaults are Wave 12's
    baseline_days: int = 28
    min_baseline_days: int = 20
    behavior_days: int = 60
    min_behavior_days: int = 40
    # LightGBM grid (D0, D1, D3, D4); D1 uses ``rates_multiclass``
    leaves: tuple = (7, 15, 31)
    rates: tuple = (0.02, 0.05)
    rates_multiclass: tuple = (0.05,)
    min_child: tuple = (50, 200)
    feature_fraction: tuple = (0.7, 1.0)
    max_trees: int = 3000
    patience: int = 100
    n_jobs: int = 6
    # D2b
    po_c: tuple = (0.01, 0.1, 1.0, 10.0)
    # D3
    quantile_levels: tuple = scoring.QUANTILE_LEVELS
    # D4 out-of-fold residuals
    folds: int = 5
    fold_block_days: int = 28
    purge_days: int = 14
    scale_floor_offset: float = 0.25        # target is log(|r| + offset)
    # B1 and the scale multiplier of B2 / D4
    windows: tuple = baselines.WINDOWS
    shrinkage: tuple = baselines.SHRINKAGE
    multipliers: tuple = locscale.SCALE_MULTIPLIERS
    # evaluation
    primary_reps: int = 2000
    secondary_reps: int = 300
