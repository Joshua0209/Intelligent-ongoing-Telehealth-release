"""``gate``, ``tune`` and ``evaluate`` of Wave 12 (PROTOCOL.md sections 2-6).

``gate`` only counts (and checks that the parameterised panel still reproduces Wave 5); ``tune`` fits every model on
``train`` and chooses hyper-parameters, the scale multipliers and ``D_best`` on ``validation`` without loading ``test``;
``evaluate`` repeats the same deterministic fits, refuses to continue if they do not reproduce ``tune``, and scores the
test rows. All outputs are aggregates; row-level probabilities go to the private run directory only.
"""
from __future__ import annotations

import sys
import zlib
from collections.abc import Callable
from dataclasses import dataclass

import numpy as np
import pandas as pd
from rhr_common import inference, learners
from rhr_common import onset as on
from rhr_common.learners import Settings as Wave8Settings

from . import baselines, bins, design, evaluate, forms, locscale, scoring
from .design import Settings

EPSILONS = (1e-5, bins.PROBABILITY_FLOOR, 1e-3)
MINIMUM_ONSETS = 30
TRAIN_EVENTS = 50


class ReproductionError(RuntimeError):
    """``evaluate`` could not reproduce the selections recorded by ``tune``."""


def log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


@dataclass
class Loaded:
    """The panel on the Wave 12 split, its feature families and a check that the default split still equals Wave 5."""

    panel: pd.DataFrame
    fams: dict
    check_regression: Callable[[], None]


def windows_of(settings: Settings | None) -> tuple:
    """``(baseline_days, min_baseline_days, behavior_days, min_behavior_days)`` of ``settings`` (Wave 12's if None)."""
    settings = settings or Settings()
    return (settings.baseline_days, settings.min_baseline_days, settings.behavior_days, settings.min_behavior_days)


def loaded_from_inputs(inputs, splits: dict = design.SPLITS, settings: Settings | None = None) -> Loaded:
    """Panel of the extended inputs on ``splits`` and the windows of ``settings``; the check re-builds the default
    (Wave 5) split and windows and compares, which is what keeps the parameterised panel code honest."""
    from rhr_common import panels
    panel = panels.extended_panel(inputs, splits=splits, windows=windows_of(settings))
    return Loaded(panel, panels.families(panel),
                  lambda: panels.assert_wave5_equal(panels.extended_panel(inputs), inputs))


def load_inputs_panel(inputs_dir, settings: Settings | None = None) -> Loaded:
    from rhr_common import panels
    return loaded_from_inputs(panels.load_inputs(inputs_dir), settings=settings)


def columns_of(fams: dict, features: str = "primary") -> list[str]:
    out = []
    for group in design.FEATURE_SETS[features]:
        out.extend(c for c in fams[group] if c not in out)
    return out


def prepare(panel: pd.DataFrame) -> pd.DataFrame:
    """Add the class index, the ceiling offset ``c_t`` and the event labels; keeps the panel's row order and index."""
    frame = panel.copy()
    frame["cls"] = bins.classes_of(frame["delta"])
    frame["offset"] = bins.ceil_offset(frame["baseline"])
    for k in bins.EVENT_THRESHOLDS:
        frame[f"y{k}"] = (frame["delta"] >= k).astype(int)
    return frame


def split_frames(frame: pd.DataFrame, names=design.SPLIT_NAMES) -> dict:
    return {name: frame[frame["split"] == name] for name in names}


def rng_for(settings: Settings, *tags) -> np.random.Generator:
    return np.random.default_rng([settings.seed, *[zlib.crc32(str(t).encode()) for t in tags]])


# ------------------------------------------------------------------------------------------------------- gate
def diagnostics(loaded: Loaded, settings: Settings | None = None) -> dict:
    """Counts and missingness only; also verifies that the parameterised panel code reproduces Wave 5."""
    loaded.check_regression()
    frame = prepare(loaded.panel)
    require_integer_grid(frame)
    parts = split_frames(frame)
    columns = columns_of(loaded.fams, settings.features if settings else "primary")
    report = {"splits": design.SPLITS, "regression_check": "passed", "features": len(columns), "per_split": {},
              "missing_share": {}}
    for name, rows in parts.items():
        persons = int(rows["participant_id"].nunique())
        if persons < design.MINIMUM_CONTRIBUTORS:
            report["per_split"][name] = {"suppressed": True}
            continue
        entry = {"rows": int(len(rows)), "persons": persons, "lowest_class_rows": int((rows["cls"] == 0).sum()),
                 "highest_class_rows": int((rows["cls"] == bins.N_CLASSES - 1).sum()),
                 "scale_non_positive": int((rows["scale"] <= 0).sum()),
                 "events": {f"ge{k}": int(rows[f"y{k}"].sum()) for k in bins.EVENT_THRESHOLDS}, "onset": {}}
        for k in on.THRESHOLDS:
            risk = on.at_risk(rows, k)
            entry["onset"][f"ge{k}"] = {"at_risk": int(risk.sum()), "onsets": int(rows.loc[risk, f"y{k}"].sum())}
        report["per_split"][name] = entry
        report["missing_share"][name] = float(rows[columns].isna().to_numpy().mean())
    test = parts["test"]
    report["test_by_half_year"] = {}
    stamp = pd.to_datetime(test["date"])
    for key, rows in test.groupby([stamp.dt.year, (stamp.dt.month - 1) // 6]):
        persons = int(rows["participant_id"].nunique())
        report["test_by_half_year"][f"{key[0]}H{key[1] + 1}"] = (
            {"rows": int(len(rows)), "persons": persons} if persons >= design.MINIMUM_CONTRIBUTORS
            else {"suppressed": True})
    report["retained_thresholds"] = retained_thresholds(test)
    report["retained_event_thresholds"] = retained_events(parts["train"], test)
    return report


def require_integer_grid(frame: pd.DataFrame, tolerance: float = 1e-9) -> None:
    """The classes assume integer ``RHR_{t+1}`` and ``b_t`` a multiple of 0.5 (``k = RHR - ceil(b)``); stop otherwise."""
    twice = frame["baseline"].to_numpy(dtype=float) * 2
    rhr_next = (frame["delta"] + frame["baseline"]).to_numpy(dtype=float)
    if (np.abs(twice - np.round(twice)) > tolerance).any() or (np.abs(rhr_next - np.round(rhr_next)) > tolerance).any():
        raise ValueError("RHR is not on the integer grid assumed by the classes")


def retained_thresholds(test: pd.DataFrame) -> list[int]:
    """Class edges ``K'`` with at least ``MINIMUM_EVENTS`` test events and non-events (frozen after ``gate``)."""
    keep = []
    for k in design.RPS_CANDIDATE_THRESHOLDS:
        events = int((test["delta"] >= k).sum())
        if events >= design.MINIMUM_EVENTS and len(test) - events >= design.MINIMUM_EVENTS:
            keep.append(int(k))
    return keep


def retained_events(train: pd.DataFrame, test: pd.DataFrame) -> list[int]:
    return [k for k in bins.EVENT_THRESHOLDS if int(test[f"y{k}"].sum()) >= design.MINIMUM_EVENTS
            and int(train[f"y{k}"].sum()) >= TRAIN_EVENTS]


# ------------------------------------------------------------------------------------------------------ fits
@dataclass
class Suite:
    """Every fitted model of one run: ``predict[name](frame)`` gives class probabilities (forms and baselines)."""

    predict: dict
    direct: dict                        # D0: {K: callable(frame) -> P(delta >= K)}
    selection: dict
    validation_rps: dict
    failures: dict
    d_best: str | None


def wave8_settings(settings: Settings) -> Wave8Settings:
    return Wave8Settings(t1_leaves=settings.leaves, t1_rates=settings.rates, t1_min_child=settings.min_child,
                         t1_feature_fraction=settings.feature_fraction, t1_max_trees=settings.max_trees,
                         t1_patience=settings.patience, n_jobs=settings.n_jobs)


def _validation_rps(model_predict, validation: pd.DataFrame, thresholds) -> float:
    return float(np.mean(scoring.rps_rows(model_predict(validation), validation["cls"].to_numpy(), thresholds)))


def fit_suite(frame: pd.DataFrame, columns: list[str], settings: Settings, thresholds, retained_events_: list[int],
              origin: pd.Timestamp) -> Suite:
    """Fit B0-B2 and D0-D4 on ``train`` and choose their free parameters on ``validation`` (test is never touched)."""
    parts = split_frames(frame, ("train", "validation"))
    train, validation = parts["train"], parts["validation"]
    thresholds = list(thresholds)
    suite = Suite({}, {}, {}, {}, {}, None)

    # B0 pooled histogram
    pooled = baselines.pooled_histogram(train["cls"].to_numpy())
    suite.predict["B0"] = lambda f, p=pooled: np.broadcast_to(p, (len(f), bins.N_CLASSES)).copy()
    suite.selection["B0"] = {}

    # B1 personal history shrunk towards B0 (counts use only labels known at each origin, over the whole panel)
    counts = {w: baselines.known_label_counts(frame["participant_id"].to_numpy(), frame["date"], frame["cls"].to_numpy(), w)
              for w in settings.windows}
    position = pd.Series(np.arange(len(frame)), index=frame.index)

    def b1(f, window, weight):
        return baselines.shrunk(counts[window][position.loc[f.index].to_numpy()], pooled, weight)
    grid = {(w, m): _validation_rps(lambda f, w=w, m=m: b1(f, w, m), validation, thresholds)
            for w in settings.windows for m in settings.shrinkage}
    window, weight = min(grid, key=grid.get)
    suite.predict["B1"] = lambda f, w=window, m=weight: b1(f, w, m)
    suite.selection["B1"] = {"window": window, "shrinkage": weight}

    # B2 regression to the mean with an empirical residual shape
    b2 = locscale.LinearLocationScale().fit(train["dev0"], train["delta"], train["scale"])

    def b2_predict(f, multiplier=1.0):
        return b2.predict(f["dev0"], f["scale"], f["offset"], multiplier)
    multiplier, _ = forms.select_multiplier(b2_predict, validation, thresholds, settings.multipliers)
    suite.predict["B2"] = lambda f, s=multiplier: b2_predict(f, s)
    suite.selection["B2"] = {"alpha": b2.alpha_, "beta": b2.beta_, "multiplier": multiplier}

    # D0 direct binary models (event probabilities only)
    for k in retained_events_:
        log(f"D0 K={k}")
        fit = learners.fit_t1(train, validation, columns, f"y{k}", wave8_settings(settings))
        suite.direct[k] = fit.predict
        suite.selection[f"D0_K{k}"] = fit.params

    # distribution forms; a failing form is recorded and left out of D_best (never retried)
    def attempt(name, builder):
        log(name)
        try:
            fitted = builder()
        except Exception as error:  # type name only: messages can carry restricted values
            suite.failures[name] = type(error).__name__
            return None
        return fitted

    d1 = attempt("D1", lambda: forms.fit_d1(train, validation, columns, settings))
    d2a = attempt("D2a", lambda: forms.fit_d2a(train, columns))
    d2b = attempt("D2b", lambda: forms.fit_d2b(train, validation, columns, settings, thresholds))
    d3 = attempt("D3", lambda: forms.fit_d3(train, validation, columns, settings))
    d4 = attempt("D4", lambda: forms.fit_d4(train, validation, columns, settings, origin))
    for name, fitted in (("D1", d1), ("D2a", d2a), ("D2b", d2b), ("D3", d3)):
        if fitted is not None:
            suite.predict[name] = fitted.proba
            suite.selection[name] = fitted.params
    if d4 is not None:
        d4_multiplier, d4_scores = forms.select_multiplier(d4.proba, validation, thresholds, settings.multipliers)
        suite.predict["D4"] = lambda f, s=d4_multiplier: d4.proba(f, s)
        suite.selection["D4"] = {**d4.params, "multiplier": d4_multiplier, "validation_rps_by_multiplier": d4_scores}
    for name, model_predict in suite.predict.items():
        try:
            suite.validation_rps[name] = _validation_rps(model_predict, validation, thresholds)
        except Exception as error:
            suite.failures[name] = type(error).__name__
    for name in list(suite.predict):
        if name in suite.failures:
            suite.predict.pop(name)
    candidates = {name: suite.validation_rps[name] for name in design.FORMS if name in suite.predict}
    suite.d_best = min(candidates, key=candidates.get) if candidates else None
    return suite


# ------------------------------------------------------------------------------------------------------ tune
def tune(loaded: Loaded, settings: Settings, thresholds, retained_events_: list[int]) -> dict:
    """Validation-only selections and ``D_best``; ``test`` rows are dropped before any fit."""
    frame = prepare(loaded.panel)
    frame = frame[frame["split"].isin(("train", "validation"))]
    origin = pd.Timestamp(design.SPLITS["train"][0])
    suite = fit_suite(frame, columns_of(loaded.fams, settings.features), settings, thresholds, retained_events_, origin)
    return {"features": settings.features, "retained_thresholds": list(thresholds),
            "retained_events": list(retained_events_),
            "selection": suite.selection, "validation_rps": suite.validation_rps, "d_best": suite.d_best,
            "failures": suite.failures}


# --------------------------------------------------------------------------------------------------- evaluate
def reliability(y, p, persons, groups: int = 10, minimum: int = design.MINIMUM_CONTRIBUTORS) -> list[dict]:
    order = np.argsort(p, kind="stable")
    cells = []
    for index in np.array_split(order, groups):
        if len(np.unique(persons[index])) < minimum:
            cells.append({"suppressed": True})
        else:
            cells.append({"n": int(len(index)), "mean_forecast": float(p[index].mean()), "event_rate": float(y[index].mean())})
    return cells


def _distribution_report(name, p_test, p_val, test, validation, thresholds, settings, counts, bootstrap, rng) -> dict:
    observed = test["cls"].to_numpy()
    rps = scoring.rps_rows(p_test, observed, thresholds)
    out = {"rps": {"mean": float(rps.mean()), "ci95_date_block": bootstrap.interval(rps, counts)}}
    out["log_score"] = {f"{eps:g}": float(scoring.logscore_rows(p_test, observed, eps).mean()) for eps in EPSILONS}
    out["floor_active_share"] = {f"{eps:g}": scoring.floor_active_share(p_test, observed, eps) for eps in EPSILONS}
    out["pinball"] = {f"{tau:g}": float(v) for tau, v in zip(scoring.QUANTILE_LEVELS,
                                                              scoring.pinball_rows(p_test, observed).mean(axis=0), strict=True)}
    pit = scoring.pit_values(p_test, observed, rng)
    out["pit"] = scoring.pit_histogram(pit)
    out["coverage"] = scoring.central_coverage(pit)
    out["mean_width_80"] = float(scoring.interval_width(p_test, 0.8).mean())
    cuts = scoring.tercile_cuts(scoring.mean_and_sd(p_val)[1])
    out["by_spread_tercile"] = scoring.calibration_by_spread(p_test, observed, test["participant_id"].to_numpy(), cuts, rng)
    return out


def _event_reports(score_test, score_val, test, validation, k, base_rate) -> dict:
    y = test[f"y{k}"].to_numpy()
    persons = test["participant_id"].to_numpy()
    out = {"all": inference.summary("all", y, score_test, persons, test["date"], base_rate)}
    out["all"]["reliability"] = reliability(y, score_test, persons)
    if k in on.THRESHOLDS:
        risk_test, risk_val = on.at_risk(test, k), on.at_risk(validation, k)
        y_o = y[risk_test]
        if int(y_o.sum()) >= MINIMUM_ONSETS:
            out["onset"] = inference.summary("onset", y_o, score_test[risk_test], persons[risk_test],
                                        test["date"][risk_test], base_rate, probability=False, detail=True)
            out["onset"]["operating_points"] = inference.operating_points(
                score_val[risk_val], validation[f"y{k}"].to_numpy()[risk_val], score_test[risk_test], y_o)
    return out


def evaluate_run(loaded: Loaded, settings: Settings, tune_record: dict) -> tuple[dict, dict]:
    """Score the test rows; returns the aggregate report and the private arrays (class probabilities and keys)."""
    thresholds = tune_record["retained_thresholds"]
    events = tune_record["retained_events"]
    frame = prepare(loaded.panel)
    origin = pd.Timestamp(design.SPLITS["train"][0])
    if tune_record.get("features", "primary") != settings.features:
        raise ReproductionError("the feature set differs from the tune run")
    columns = columns_of(loaded.fams, settings.features)
    suite = fit_suite(frame, columns, settings, thresholds, events, origin)
    if suite.d_best != tune_record["d_best"] or any(
            abs(suite.validation_rps[name] - value) > 1e-9 for name, value in tune_record["validation_rps"].items()
            if name in suite.validation_rps):
        raise ReproductionError("the fits did not reproduce the tune run")
    parts = split_frames(frame)
    train, validation, test = parts["train"], parts["validation"], parts["test"]
    if test["participant_id"].nunique() < design.MINIMUM_CONTRIBUTORS:
        raise RuntimeError("the test split has fewer than 10 contributors")
    report = {"d_best": suite.d_best, "retained_thresholds": thresholds, "retained_events": events,
              "selection": suite.selection, "failures": dict(suite.failures), "models": {}, "primary": {},
              "descriptive": {}, "test_rows": int(len(test)), "test_persons": int(test["participant_id"].nunique())}
    bootstrap = evaluate.RowLossBootstrap(test["date"], origin)
    primary_counts = bootstrap.counts(settings.primary_reps, rng_for(settings, "primary"))
    secondary_counts = bootstrap.counts(settings.secondary_reps, rng_for(settings, "secondary"))
    arrays = {"participant_id": test["participant_id"].to_numpy(dtype=str),
              "date": pd.to_datetime(test["date"]).dt.strftime("%Y-%m-%d").to_numpy(dtype=str),
              "observed_class": test["cls"].to_numpy()}
    p_test, p_val, losses = {}, {}, {}
    for name, predict in suite.predict.items():
        try:
            p_test[name], p_val[name] = predict(test), predict(validation)
            bins.check_proba(p_test[name])
            bins.check_proba(p_val[name])
        except Exception as error:
            report["failures"][name] = type(error).__name__
            p_test.pop(name, None)
            p_val.pop(name, None)
            continue
        losses[name] = scoring.rps_rows(p_test[name], test["cls"].to_numpy(), thresholds)
        arrays[f"proba_{name}"] = p_test[name].astype(np.float32)
        report["models"][name] = _distribution_report(name, p_test[name], p_val[name], test, validation, thresholds,
                                                      settings, secondary_counts, bootstrap, rng_for(settings, "pit", name))
    # event probabilities (T_all) and onset detection for every model and for the direct models D0
    score_test = {name: {k: bins.exceed(p, k) for k in events} for name, p in p_test.items()}
    score_val = {name: {k: bins.exceed(p, k) for k in events} for name, p in p_val.items()}
    for k in events:
        if k in suite.direct:
            score_test.setdefault("D0", {})[k] = suite.direct[k](test)
            score_val.setdefault("D0", {})[k] = suite.direct[k](validation)
    for name, by_k in score_test.items():
        entry = report["models"].setdefault(name, {})
        entry["events"] = {}
        for k, score in by_k.items():
            entry["events"][f"ge{k}"] = _event_reports(score, score_val[name][k], test, validation, k,
                                                       float(train[f"y{k}"].mean()))
    # pre-registered primary family (Holm over 5)
    family = {}
    best = suite.d_best
    if best in losses and "B2" in losses:
        family["rps: D_best vs B2"] = bootstrap.compare(losses[best], losses["B2"], primary_counts)
    if best in score_test:
        for k in [k for k in on.THRESHOLDS if k in events and k in suite.direct]:
            y = test[f"y{k}"].to_numpy()
            brier = evaluate.event_evaluator("all", y, test["date"], origin)
            family[f"all K={k}: D_best vs D0"] = brier.compare(score_test[best][k], score_test["D0"][k], primary_counts)
            risk = on.at_risk(test, k)
            if int(y[risk].sum()) >= MINIMUM_ONSETS:
                auroc = evaluate.event_evaluator("onset", y[risk], test["date"][risk], origin)
                onset_counts = auroc.counts(settings.primary_reps, rng_for(settings, "onset", k))
                family[f"onset K={k}: D_best vs D0"] = auroc.compare(score_test[best][k][risk], score_test["D0"][k][risk],
                                                                     onset_counts)
    report["primary"] = evaluate.add_holm(family)
    # descriptive comparisons: every distribution model against the baselines and the other forms
    names = list(losses)
    for a in names:
        for b in names:
            if a != b and (b in design.BASELINES or (a in design.FORMS and b in design.FORMS and a < b)):
                report["descriptive"][f"rps: {a} vs {b}"] = bootstrap.compare(losses[a], losses[b], secondary_counts)
    if best in score_test:
        for k in [k for k in events if k not in on.THRESHOLDS and k in suite.direct]:
            brier = evaluate.event_evaluator("all", test[f"y{k}"].to_numpy(), test["date"], origin)
            report["descriptive"][f"all K={k}: D_best vs D0"] = brier.compare(score_test[best][k], score_test["D0"][k],
                                                                              secondary_counts)
    return report, arrays
