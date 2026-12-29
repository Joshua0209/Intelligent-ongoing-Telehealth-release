"""Candidate distribution forms D1-D4 (PROTOCOL.md section 4.3). D0 reuses the Wave 8 binary LightGBM.

Every ``fit_*`` function fits on the rows given as ``train``; ``validation`` only chooses hyper-parameters, tree counts
and the scale multiplier. Each fitted object returns an ``(n, bins.N_CLASSES)`` probability matrix from ``proba(frame)``.
Frames need ``delta``, ``baseline`` (``b_t``) and ``date``; the continuous forms (D3, D4) are discretised with
``bins.edge_points``.
"""
from __future__ import annotations

import itertools
import warnings
from dataclasses import dataclass, field

import numpy as np
import pandas as pd
from joblib import Parallel, delayed
from rhr_common import learners
from scipy.interpolate import PchipInterpolator
from sklearn.linear_model import LogisticRegression

from . import bins, locscale, scoring
from .design import Settings

LGB_METRIC = {"multiclass": "multi_logloss", "regression": "l2", "quantile": "quantile"}
ANCHOR = 10.5            # D3: F = 0 at -ANCHOR and F = 1 at +ANCHOR


@dataclass
class Fitted:
    """A fitted form: ``proba(frame)`` returns class probabilities; ``params`` and ``info`` are for the run record."""

    form: str
    columns: list
    proba: object
    params: dict = field(default_factory=dict)
    info: dict = field(default_factory=dict)


# ------------------------------------------------------------------------------------------------- LightGBM engine
def configs(settings: Settings, rates=None) -> list[dict]:
    return [{"num_leaves": n, "learning_rate": lr, "min_child_samples": m, "feature_fraction": f}
            for n, lr, m, f in itertools.product(settings.leaves, settings.rates if rates is None else rates,
                                                 settings.min_child, settings.feature_fraction)]


def _params(config: dict, objective: str, seed: int, num_class: int | None, alpha: float | None) -> dict:
    params = {"objective": objective, "metric": LGB_METRIC[objective], "learning_rate": config["learning_rate"],
              "num_leaves": config["num_leaves"], "min_data_in_leaf": config["min_child_samples"],
              "feature_fraction": config["feature_fraction"], "bagging_fraction": 1.0, "bagging_freq": 0,
              "seed": seed, "deterministic": True, "force_row_wise": True, "num_threads": 1, "verbose": -1}
    if num_class is not None:
        params["num_class"] = num_class
    if alpha is not None:
        params["alpha"] = alpha
    return params


def _lgb_search_one(x, y, xv, yv, config, objective, settings: Settings, num_class, alpha):
    import lightgbm as lgb
    params = _params(config, objective, 0, num_class, alpha)
    train_set = lgb.Dataset(x, label=y, params={"verbose": -1})
    valid_set = lgb.Dataset(xv, label=yv, reference=train_set, params={"verbose": -1})
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        booster = lgb.train(params, train_set, num_boost_round=settings.max_trees, valid_sets=[valid_set],
                            callbacks=[lgb.early_stopping(settings.patience, first_metric_only=True, verbose=False)])
    loss = float(booster.best_score["valid_0"][LGB_METRIC[objective]])
    return booster, loss, int(booster.best_iteration or settings.max_trees)


def lgb_search(x, y, xv, yv, grid: list[dict], objective: str, settings: Settings, num_class=None, alpha=None):
    """Grid search with validation early stopping; returns ``(booster, validation loss, trees, config)`` of the best."""
    results = Parallel(n_jobs=max(1, min(settings.n_jobs, len(grid))))(
        delayed(_lgb_search_one)(x, y, xv, yv, g, objective, settings, num_class, alpha) for g in grid)
    best = int(np.argmin([loss for _, loss, _ in results]))
    booster, loss, trees = results[best]
    return booster, loss, trees, grid[best]


def lgb_fixed(x, y, config: dict, objective: str, trees: int, settings: Settings, num_class=None, alpha=None):
    """Fit exactly ``trees`` rounds (no validation data), used for out-of-fold fits."""
    import lightgbm as lgb
    params = _params(config, objective, 0, num_class, alpha)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return lgb.train(params, lgb.Dataset(x, label=y, params={"verbose": -1}), num_boost_round=trees)


def _matrix(frame: pd.DataFrame, columns) -> np.ndarray:
    return frame[list(columns)].to_numpy(dtype=float)


def _normalised(proba: np.ndarray) -> np.ndarray:
    proba = np.clip(proba, 0.0, None)
    return proba / proba.sum(axis=1, keepdims=True)


# ------------------------------------------------------------------------------------------------------------- D1
def fit_d1(train, validation, columns, settings: Settings) -> Fitted:
    """Multiclass LightGBM over the 20 classes; selected by validation multi-class log loss."""
    columns = list(columns)
    booster, loss, trees, config = lgb_search(
        _matrix(train, columns), bins.classes_of(train["delta"]), _matrix(validation, columns),
        bins.classes_of(validation["delta"]), configs(settings, settings.rates_multiclass), "multiclass", settings,
        num_class=bins.N_CLASSES)

    def proba(frame):
        return _normalised(booster.predict(_matrix(frame, columns), num_iteration=trees))
    return Fitted("D1", columns, proba, {**config, "n_trees": trees}, {"validation_multi_logloss": loss})


# ------------------------------------------------------------------------------------------------------------- D2
def _stack(matrix: np.ndarray, delta: np.ndarray | None):
    """Repeat every row once per threshold in ``bins.EDGES``; returns (stacked matrix, threshold column, labels)."""
    n, t = len(matrix), len(bins.EDGES)
    stacked = np.repeat(matrix, t, axis=0)
    thresholds = np.tile(bins.EDGES.astype(float), n)
    labels = None if delta is None else (np.repeat(delta, t) >= thresholds).astype(int)
    return stacked, thresholds, labels


def fit_d2a(train, columns) -> Fitted:
    """Monotone boosting over ``(features, threshold)``; the probability falls with the threshold by construction."""
    columns = list(columns)
    x, thresholds, y = _stack(_matrix(train, columns), train["delta"].to_numpy(dtype=float))
    model = learners.hgb(monotonic_cst=[0] * len(columns) + [-1]).fit(np.column_stack([x, thresholds]), y)

    def proba(frame):
        rows = _matrix(frame, columns)
        stacked, thr, _ = _stack(rows, None)
        survive = model.predict_proba(np.column_stack([stacked, thr]))[:, 1].reshape(len(rows), len(bins.EDGES))
        return bins.proba_from_survival(survive)
    return Fitted("D2a", columns, proba, {"max_depth": 3, "learning_rate": 0.05, "max_iter": 200})


class _ProportionalOdds:
    """Cumulative-logit model: shared slopes, one intercept per threshold (stacked rows, per-threshold dummies)."""

    DUMMY_SCALE = 10.0            # a large scale makes the L2 penalty on the intercepts negligible

    def __init__(self, columns, c: float):
        self.columns, self.c = list(columns), c

    def fit(self, frame):
        self.prep_ = learners.Prep(self.columns).fit(frame)
        stacked, thresholds, y = _stack(self.prep_.transform(frame), frame["delta"].to_numpy(dtype=float))
        dummies = np.zeros((len(thresholds), len(bins.EDGES)))
        dummies[np.arange(len(thresholds)), np.searchsorted(bins.EDGES, thresholds)] = self.DUMMY_SCALE
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            self.model_ = LogisticRegression(C=self.c, fit_intercept=False, max_iter=3000).fit(
                np.column_stack([stacked, dummies]), y)
        return self

    def proba(self, frame):
        x = self.prep_.transform(frame)
        d = x.shape[1]
        coefficients = self.model_.coef_[0]
        score = x @ coefficients[:d]
        intercepts = coefficients[d:] * self.DUMMY_SCALE
        survive = 1.0 / (1.0 + np.exp(-(score[:, None] + intercepts[None, :])))
        return bins.proba_from_survival(survive)


def fit_d2b(train, validation, columns, settings: Settings, thresholds) -> Fitted:
    """Proportional-odds logistic; ``C`` by validation threshold-averaged Brier over ``thresholds``."""
    best, best_score = None, np.inf
    observed = bins.classes_of(validation["delta"])
    for c in settings.po_c:
        model = _ProportionalOdds(columns, c).fit(train)
        score = float(np.mean(scoring.rps_rows(model.proba(validation), observed, thresholds)))
        if score < best_score:
            best, best_score = model, score
    return Fitted("D2b", list(columns), best.proba, {"C": best.c}, {"validation_rps": best_score})


# ------------------------------------------------------------------------------------------------------------- D3
def proba_from_quantiles(quantiles: np.ndarray, levels, offset) -> np.ndarray:
    """Class probabilities from predicted quantiles of ``delta``: PCHIP through ``(q_tau, tau)`` with end anchors."""
    levels = np.asarray(levels, dtype=float)
    q = np.clip(np.sort(np.asarray(quantiles, dtype=float), axis=1), -ANCHOR + 0.1, ANCHOR - 0.1)
    q = q + 1e-6 * np.arange(q.shape[1])[None, :]                    # strictly increasing for PCHIP
    x = bins.edge_points(offset)
    cdf_at_edges = np.empty_like(x)
    ys = np.concatenate([[0.0], levels, [1.0]])
    for i in range(len(q)):
        xs = np.concatenate([[-ANCHOR], q[i], [ANCHOR]])
        cdf_at_edges[i] = PchipInterpolator(xs, ys, extrapolate=False)(x[i])
    return bins.proba_from_edge_cdf(np.nan_to_num(cdf_at_edges, nan=0.0))


def fit_d3(train, validation, columns, settings: Settings) -> Fitted:
    """One quantile LightGBM per level (hyper-parameters per level by validation pinball loss)."""
    columns = list(columns)
    xt, xv = _matrix(train, columns), _matrix(validation, columns)
    yt, yv = train["delta"].to_numpy(dtype=float), validation["delta"].to_numpy(dtype=float)
    boosters, trees, chosen, losses = [], [], [], []
    for tau in settings.quantile_levels:
        booster, loss, n_trees, config = lgb_search(xt, yt, xv, yv, configs(settings), "quantile", settings, alpha=tau)
        boosters.append(booster)
        trees.append(n_trees)
        chosen.append(config)
        losses.append(loss)

    def native_quantiles(frame):
        x = _matrix(frame, columns)
        return np.column_stack([b.predict(x, num_iteration=t) for b, t in zip(boosters, trees, strict=True)])

    def proba(frame):
        return proba_from_quantiles(native_quantiles(frame), settings.quantile_levels, bins.ceil_offset(frame["baseline"]))
    return Fitted("D3", columns, proba, {"levels": list(settings.quantile_levels), "configs": chosen, "n_trees": trees},
                  {"validation_pinball": dict(zip(map(str, settings.quantile_levels), losses, strict=True)),
                   "native_quantiles": native_quantiles})


# ------------------------------------------------------------------------------------------------------------- D4
def fold_ids(dates, origin: pd.Timestamp, settings: Settings) -> np.ndarray:
    """28-day date blocks dealt round-robin into ``settings.folds`` folds."""
    days = (pd.to_datetime(pd.Series(dates)) - origin).dt.days.to_numpy()
    return (days // settings.fold_block_days) % settings.folds


def purged_training_rows(dates, origin: pd.Timestamp, held: np.ndarray, purge_days: int) -> np.ndarray:
    """Rows outside the held-out fold and more than ``purge_days`` away from every held-out date."""
    days = (pd.to_datetime(pd.Series(dates)) - origin).dt.days.to_numpy()
    held_days = np.unique(days[held])
    position = np.searchsorted(held_days, days)
    below = held_days[np.clip(position - 1, 0, len(held_days) - 1)]
    above = held_days[np.clip(position, 0, len(held_days) - 1)]
    distance = np.minimum(np.abs(days - below), np.abs(days - above))
    return ~held & (distance > purge_days)


def _oof(x, y, folds, dates, origin, config, trees, settings: Settings):
    """Out-of-fold predictions of a regression LightGBM with fixed hyper-parameters and tree count."""
    out = np.full(len(y), np.nan)
    for f in range(settings.folds):
        held = folds == f
        if not held.any():
            continue
        fit_rows = purged_training_rows(dates, origin, held, settings.purge_days)
        booster = lgb_fixed(x[fit_rows], y[fit_rows], config, "regression", trees, settings)
        out[held] = booster.predict(x[held])
    return out


def fit_d4(train, validation, columns, settings: Settings, origin: pd.Timestamp) -> Fitted:
    """Location (mean) and scale (log absolute residual) LightGBMs with an out-of-fold empirical residual shape.

    The residual shape is taken from out-of-fold residuals inside ``train`` so it is not too narrow; the validation
    set only chooses hyper-parameters, tree counts and (outside this function) the scale multiplier.
    """
    columns = list(columns)
    xt, xv = _matrix(train, columns), _matrix(validation, columns)
    yt, yv = train["delta"].to_numpy(dtype=float), validation["delta"].to_numpy(dtype=float)
    grid = configs(settings)
    mu_model, mu_loss, mu_trees, mu_config = lgb_search(xt, yt, xv, yv, grid, "regression", settings)
    folds = fold_ids(train["date"], origin, settings)
    dates = train["date"]
    residual = yt - _oof(xt, yt, folds, dates, origin, mu_config, mu_trees, settings)
    log_target = np.log(np.abs(residual) + settings.scale_floor_offset)
    validation_target = np.log(np.abs(yv - mu_model.predict(xv, num_iteration=mu_trees)) + settings.scale_floor_offset)
    sigma_model, sigma_loss, sigma_trees, sigma_config = lgb_search(xt, log_target, xv, validation_target, grid,
                                                                    "regression", settings)
    sigma_oof = np.exp(_oof(xt, log_target, folds, dates, origin, sigma_config, sigma_trees, settings))
    shape = locscale.ResidualShape(residual / sigma_oof)

    def location_scale(frame):
        x = _matrix(frame, columns)
        return mu_model.predict(x, num_iteration=mu_trees), np.exp(sigma_model.predict(x, num_iteration=sigma_trees))

    def proba(frame, multiplier: float = 1.0):
        mu, sigma = location_scale(frame)
        return locscale.proba_from_location_scale(mu, sigma, bins.ceil_offset(frame["baseline"]), shape, multiplier)
    return Fitted("D4", columns, proba,
                  {"mu": {**mu_config, "n_trees": mu_trees}, "sigma": {**sigma_config, "n_trees": sigma_trees}},
                  {"validation_l2": {"mu": mu_loss, "log_abs_residual": sigma_loss}, "location_scale": location_scale,
                   "shape": shape})


def select_multiplier(predict, validation, thresholds, multipliers) -> tuple[float, dict]:
    """Scale multiplier of a location-scale form by validation RPS (``predict(frame, multiplier)``)."""
    observed = bins.classes_of(validation["delta"])
    scores = {float(m): float(np.mean(scoring.rps_rows(predict(validation, m), observed, thresholds)))
              for m in multipliers}
    best = min(scores, key=lambda m: (scores[m], abs(m - 1.0)))
    return best, scores
