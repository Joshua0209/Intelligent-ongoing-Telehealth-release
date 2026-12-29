"""D1 with a chosen LightGBM seed or fixed hyper-parameters, and D4 whose location and scale models use different columns.

With ``seed=0``, ``config=None`` and identical location and scale columns these reproduce Wave 12's ``forms.fit_d1`` and
``forms.fit_d4`` exactly (the tests compare them); ``rhr_distribution`` itself is not changed. Every fit uses only the
``train`` rows it is given; ``validation`` chooses hyper-parameters, tree counts and (outside) the scale multiplier.
"""
from __future__ import annotations

import warnings

import numpy as np
from joblib import Parallel, delayed
from rhr_distribution import bins, forms, locscale
from rhr_distribution.design import Settings

CONFIG_KEYS = ("num_leaves", "learning_rate", "min_child_samples", "feature_fraction")


def config_of(params: dict) -> dict:
    """The hyper-parameters of a fitted form (drops the tree count and anything else recorded next to them)."""
    return {key: params[key] for key in CONFIG_KEYS}


def _search_one(x, y, xv, yv, config: dict, seed: int, settings: Settings):
    import lightgbm as lgb
    params = forms._params(config, "multiclass", seed, bins.N_CLASSES, None)
    train_set = lgb.Dataset(x, label=y, params={"verbose": -1})
    valid_set = lgb.Dataset(xv, label=yv, reference=train_set, params={"verbose": -1})
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        booster = lgb.train(params, train_set, num_boost_round=settings.max_trees, valid_sets=[valid_set],
                            callbacks=[lgb.early_stopping(settings.patience, first_metric_only=True, verbose=False)])
    return booster, float(booster.best_score["valid_0"]["multi_logloss"]), int(booster.best_iteration or settings.max_trees)


def fit_d1(train, validation, columns, settings: Settings, seed: int = 0, config: dict | None = None) -> forms.Fitted:
    """Multiclass LightGBM over the 20 classes.

    ``config=None`` searches the Wave 12 grid and picks the validation multi-class log loss minimum; a given ``config``
    is fitted as is (the number of trees still comes from validation early stopping).
    """
    columns = list(columns)
    grid = forms.configs(settings, settings.rates_multiclass) if config is None else [dict(config)]
    x, y = forms._matrix(train, columns), bins.classes_of(train["delta"])
    xv, yv = forms._matrix(validation, columns), bins.classes_of(validation["delta"])
    results = Parallel(n_jobs=max(1, min(settings.n_jobs, len(grid))))(
        delayed(_search_one)(x, y, xv, yv, g, seed, settings) for g in grid)
    best = int(np.argmin([loss for _, loss, _ in results]))
    booster, loss, trees = results[best]

    def proba(frame):
        return forms._normalised(booster.predict(forms._matrix(frame, columns), num_iteration=trees))
    return forms.Fitted("D1", columns, proba, {**grid[best], "n_trees": trees, "seed": seed},
                        {"validation_multi_logloss": loss})


def fit_d4(train, validation, mu_columns, sigma_columns, settings: Settings, origin) -> forms.Fitted:
    """D4 (PROTOCOL.md section 4.3) with ``mu_columns`` for the location and ``sigma_columns`` for the scale models."""
    mu_columns, sigma_columns = list(mu_columns), list(sigma_columns)
    xt_mu, xv_mu = forms._matrix(train, mu_columns), forms._matrix(validation, mu_columns)
    xt_sigma, xv_sigma = forms._matrix(train, sigma_columns), forms._matrix(validation, sigma_columns)
    yt, yv = train["delta"].to_numpy(dtype=float), validation["delta"].to_numpy(dtype=float)
    grid = forms.configs(settings)
    mu_model, mu_loss, mu_trees, mu_config = forms.lgb_search(xt_mu, yt, xv_mu, yv, grid, "regression", settings)
    folds = forms.fold_ids(train["date"], origin, settings)
    dates = train["date"]
    residual = yt - forms._oof(xt_mu, yt, folds, dates, origin, mu_config, mu_trees, settings)
    log_target = np.log(np.abs(residual) + settings.scale_floor_offset)
    validation_target = np.log(np.abs(yv - mu_model.predict(xv_mu, num_iteration=mu_trees)) + settings.scale_floor_offset)
    sigma_model, sigma_loss, sigma_trees, sigma_config = forms.lgb_search(
        xt_sigma, log_target, xv_sigma, validation_target, grid, "regression", settings)
    sigma_oof = np.exp(forms._oof(xt_sigma, log_target, folds, dates, origin, sigma_config, sigma_trees, settings))
    shape = locscale.ResidualShape(residual / sigma_oof)

    def proba(frame, multiplier: float = 1.0):
        mu = mu_model.predict(forms._matrix(frame, mu_columns), num_iteration=mu_trees)
        sigma = np.exp(sigma_model.predict(forms._matrix(frame, sigma_columns), num_iteration=sigma_trees))
        return locscale.proba_from_location_scale(mu, sigma, bins.ceil_offset(frame["baseline"]), shape, multiplier)
    return forms.Fitted("D4", mu_columns, proba,
                        {"mu": {**mu_config, "n_trees": mu_trees}, "sigma": {**sigma_config, "n_trees": sigma_trees}},
                        {"validation_l2": {"mu": mu_loss, "log_abs_residual": sigma_loss}, "shape": shape})
