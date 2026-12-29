"""Settings and the LightGBM / logistic fitting helpers shared by the forecast studies."""
from __future__ import annotations

import itertools
import warnings
from collections.abc import Callable
from dataclasses import dataclass, field

import numpy as np
from joblib import Parallel, delayed
from sklearn.ensemble import HistGradientBoostingClassifier

SEED = 20261223

EPS = 1e-6


@dataclass(frozen=True)
class Settings:
    """Frozen values (PROTOCOL.md); tests shrink them, runs never do."""

    seed: int = SEED
    l1_c: tuple = (0.001, 0.003, 0.01, 0.03, 0.1, 1.0)
    l1_ratios: tuple = (0.0, 0.5)
    l1_max_iter: int = 5000
    t1_leaves: tuple = (7, 15, 31)
    t1_rates: tuple = (0.02, 0.05)
    t1_min_child: tuple = (50, 200)
    t1_feature_fraction: tuple = (0.7, 1.0)
    t1_max_trees: int = 3000
    t1_patience: int = 100
    t2_trees: int = 500
    t2_leaf: tuple = (50, 200)
    primary_reps: int = 2000
    secondary_reps: int = 300
    permutation_repeats: int = 5
    shap_rows: int = 5000
    coefficient_reps: int = 300
    learning_fractions: tuple = (0.25, 0.5, 1.0)
    learning_seeds: tuple = (0, 1, 2)
    n_jobs: int = 6


@dataclass
class Fit:
    """A fitted learner: ``predict(frame)`` returns probabilities; ``params`` are the selected hyper-parameters."""

    learner: str
    columns: list
    params: dict
    predict: Callable
    validation_log_loss: float
    estimator: object = None
    prep: object = None
    info: dict = field(default_factory=dict)


def _clip(p):
    return np.clip(np.asarray(p, dtype=float), EPS, 1 - EPS)


def _jobs(settings: Settings, count: int) -> int:
    return max(1, min(settings.n_jobs, count))


# ------------------------------------------------------------------------------------------------------------- T1
def _t1_fit(xt, yt, xv, yv, params, settings: Settings):
    import lightgbm as lgb
    model = lgb.LGBMClassifier(
        objective="binary", n_estimators=settings.t1_max_trees, learning_rate=params["learning_rate"],
        num_leaves=params["num_leaves"], min_child_samples=params["min_child_samples"],
        colsample_bytree=params["feature_fraction"], subsample=1.0, subsample_freq=0, random_state=0,
        deterministic=True, force_row_wise=True, n_jobs=1, verbose=-1)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")       # LightGBM 4.7 announces a rename of eval_set; behaviour is unchanged
        model.fit(xt, yt, eval_set=[(xv, yv)], eval_metric="binary_logloss",
                  callbacks=[lgb.early_stopping(settings.t1_patience, first_metric_only=True, verbose=False)])
    return model, float(model.best_score_["valid_0"]["binary_logloss"])


def t1_grid(settings: Settings) -> list[dict]:
    return [{"num_leaves": n, "learning_rate": lr, "min_child_samples": m, "feature_fraction": f}
            for n, lr, m, f in itertools.product(settings.t1_leaves, settings.t1_rates, settings.t1_min_child,
                                                 settings.t1_feature_fraction)]


def fit_t1(train, validation, columns, y_column, settings: Settings, params: dict | None = None) -> Fit:
    """LightGBM; the grid is searched on validation log loss (NaN handled natively). ``params`` fixes the four
    hyper-parameters (ablations, explanations); the tree count is then still set by validation early stopping."""
    columns = list(columns)
    xt, xv = train[columns].to_numpy(dtype=float), validation[columns].to_numpy(dtype=float)
    yt, yv = train[y_column].to_numpy(), validation[y_column].to_numpy()
    grid = [{k: params[k] for k in ("num_leaves", "learning_rate", "min_child_samples", "feature_fraction")}] \
        if params else t1_grid(settings)
    results = Parallel(n_jobs=_jobs(settings, len(grid)))(delayed(_t1_fit)(xt, yt, xv, yv, g, settings) for g in grid)
    best = int(np.argmin([loss for _, loss in results]))
    model, loss = results[best]
    trees = int(model.best_iteration_ or settings.t1_max_trees)

    def predict(frame):
        return _clip(model.predict_proba(frame[columns].to_numpy(dtype=float))[:, 1])
    return Fit("T1", columns, {**grid[best], "n_trees": trees}, predict, loss, model,
               info={"grid_size": len(grid), "hit_tree_cap": bool(trees >= settings.t1_max_trees)})


def hgb(**kwargs) -> HistGradientBoostingClassifier:
    return HistGradientBoostingClassifier(max_depth=3, learning_rate=0.05, max_iter=200, l2_regularization=1.0,
                                          early_stopping=False, random_state=0, **kwargs)


class Prep:
    """Median imputation, missing indicators and standardisation learned from the fitting rows only."""

    def __init__(self, columns):
        self.columns = list(columns)

    def fit(self, frame):
        values = frame[self.columns].to_numpy(dtype=float)
        with np.errstate(all="ignore"):
            medians = np.nanmedian(values, axis=0)
        self.medians_ = np.where(np.isfinite(medians), medians, 0.0)
        self.indicator_ = np.flatnonzero(np.isnan(values).any(axis=0))
        design = self._raw(frame)
        self.mean_, std = design.mean(axis=0), design.std(axis=0)
        self.std_ = np.where(std > 0, std, 1.0)
        return self

    def _raw(self, frame):
        values = frame[self.columns].to_numpy(dtype=float)
        missing = np.isnan(values)
        return np.column_stack([np.where(missing, self.medians_, values), missing[:, self.indicator_].astype(float)])

    def transform(self, frame):
        return (self._raw(frame) - self.mean_) / self.std_
