"""``gate``, ``tune`` and ``evaluate`` of Wave 14 (PROTOCOL.md).

``gate`` only counts and compares keys with the Wave 12 runs; ``tune`` fits every model on ``train``, chooses hyper-parameters
and scale multipliers on ``validation`` without loading ``test``, and checks that the base models reproduce Wave 12's
``tune``; ``evaluate`` repeats the same deterministic fits, refuses to continue if they do not reproduce ``tune``, and
scores the test rows. All outputs are aggregates; row-level probabilities go to the private run directory only.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
import pandas as pd
from rhr_common import learners
from rhr_common import onset as on
from rhr_distribution import bins, evaluate, forms, scoring
from rhr_distribution import study as wave12
from rhr_distribution.study import (  # noqa: F401
    Loaded,
    load_inputs_panel,
    log,
    prepare,
    rng_for,
    split_frames,
)

from . import design, fitters, rules
from .design import Settings

TOLERANCE = 1e-9
D4_PREFIX = "D4:"


class ReproductionError(RuntimeError):
    """The fits did not reproduce an earlier record (Wave 12 ``tune`` or this experiment's own ``tune``)."""


class KeyMismatch(RuntimeError):
    """The panel keys, counts or labels differ from the Wave 12 runs this experiment is paired with."""


# ------------------------------------------------------------------------------------------------------ features
def columns_of(fams: dict, name: str) -> list[str]:
    out: list[str] = []
    for group in design.FEATURE_SETS[name]:
        out.extend(c for c in fams[group] if c not in out)
    return out


def check_families(fams: dict) -> None:
    """Every family of the ladder exists, the environment families do not overlap, and the oracle stays in ``A5``."""
    needed = {group for groups in design.FEATURE_SETS.values() for group in groups}
    missing = sorted(group for group in needed if not fams.get(group))
    if missing:
        raise ValueError(f"feature families missing or empty: {', '.join(missing)}")
    environment = ["E", *[f"Ep{y}" for y in (1092, 1456, 1820)], "EO"]
    for i, a in enumerate(environment):
        for b in environment[i + 1:]:
            if set(fams[a]) & set(fams[b]):
                raise ValueError(f"environment families {a} and {b} share columns")
    oracle = {c for group in design.ORACLE_FAMILIES for c in fams[group]}
    for name in design.FEATURE_SETS:
        if name != design.ORACLE and oracle & set(columns_of(fams, name)):
            raise ValueError(f"oracle columns leaked into {name}")


# ---------------------------------------------------------------------------------------------------------- gate
def _environment_report(frame: pd.DataFrame, fams: dict) -> dict:
    """Missingness of the environment families per split (aggregate only; a family that is empty in a split stops the run)."""
    out = {"sets": {name: {"columns": len(columns_of(fams, name))} for name in design.FEATURE_SETS}, "families": {}}
    parts = split_frames(frame)
    for group in ("E", "Ep1092", "Ep1456", "Ep1820", "EO"):
        columns = fams[group]
        out["families"][group] = {"columns": len(columns), "missing_share": {}, "fully_missing_columns": {}}
        for name, rows in parts.items():
            if rows["participant_id"].nunique() < design.MINIMUM_CONTRIBUTORS:
                out["families"][group]["missing_share"][name] = None
                continue
            block = rows[columns]
            if block.isna().all().all():
                raise ValueError(f"environment family {group} is entirely missing in split {name}")
            out["families"][group]["missing_share"][name] = float(block.isna().to_numpy().mean())
            out["families"][group]["fully_missing_columns"][name] = int(block.isna().all().sum())
    return out


def check_reference(report: dict, test: pd.DataFrame, reference: dict) -> dict:
    """Compare thresholds, per-split counts and the test keys and labels with the Wave 12 ``gate-001`` and ``eval-001``."""
    gate = reference["gate"]
    for key in ("retained_thresholds", "retained_event_thresholds"):
        if list(gate[key]) != list(report[key]):
            raise KeyMismatch(f"{key} differ from the Wave 12 gate")
    for name in design.SPLIT_NAMES:
        ours, theirs = report["per_split"].get(name, {}), gate["per_split"].get(name, {})
        if any(ours.get(field) != theirs.get(field) for field in ("rows", "persons", "suppressed")):
            raise KeyMismatch(f"the counts of split {name} differ from the Wave 12 gate")
    keys = reference["keys"]
    theirs = pd.DataFrame({"participant_id": np.asarray(keys["participant_id"]).astype(str),
                           "date": np.asarray(keys["date"]).astype(str), "cls": np.asarray(keys["observed_class"])})
    ours = pd.DataFrame({"participant_id": test["participant_id"].astype(str).to_numpy(),
                         "date": pd.to_datetime(test["date"]).dt.strftime("%Y-%m-%d").to_numpy(),
                         "cls": test["cls"].to_numpy()})
    merged = ours.merge(theirs, on=["participant_id", "date"], how="outer", suffixes=("", "_ref"), indicator=True)
    if len(ours) != len(theirs) or (merged["_merge"] != "both").any():
        raise KeyMismatch("the test keys differ from the Wave 12 evaluation")
    if (merged["cls"] != merged["cls_ref"]).any():
        raise KeyMismatch("the test classes differ from the Wave 12 evaluation")
    return {"thresholds_match": True, "counts_match": True, "test_keys_and_classes_match": True}


def diagnostics(loaded: Loaded, settings: Settings | None = None, reference: dict | None = None) -> dict:
    """Counts, environment missingness and (with ``reference``) the key check; fits no model."""
    settings = settings or Settings()
    check_families(loaded.fams)
    report = wave12.diagnostics(loaded, settings)
    frame = prepare(loaded.panel)
    report["environment"] = _environment_report(frame, loaded.fams)
    if reference is not None:
        report["reference"] = check_reference(report, split_frames(frame)["test"], reference)
    return report


# ------------------------------------------------------------------------------------------------------- fits
@dataclass
class Fits:
    """Every fitted model of one run."""

    d1: dict = field(default_factory=dict)       # name -> forms.Fitted
    d0: dict = field(default_factory=dict)       # name -> {K: predict}
    d4: dict = field(default_factory=dict)       # variant -> (forms.Fitted, multiplier)
    selection: dict = field(default_factory=dict)
    validation_rps: dict = field(default_factory=dict)
    validation_logloss: dict = field(default_factory=dict)
    failures: dict = field(default_factory=dict)


def _validation_rps(predict, validation: pd.DataFrame, thresholds) -> float:
    return float(np.mean(scoring.rps_rows(predict(validation), validation["cls"].to_numpy(), thresholds)))


def fit_models(frame: pd.DataFrame, fams: dict, settings: Settings, thresholds, events, origin: pd.Timestamp) -> Fits:
    """Fit every model of PROTOCOL.md section 3 on ``train``; ``validation`` chooses the free parameters (never ``test``)."""
    check_families(fams)
    parts = split_frames(frame, ("train", "validation"))
    train, validation = parts["train"], parts["validation"]
    thresholds = list(thresholds)
    fits = Fits()
    columns = {name: columns_of(fams, name) for name in design.FEATURE_SETS}

    def attempt(name, builder):
        log(name)
        try:
            return builder()
        except Exception as error:  # type name only: messages can carry restricted values
            fits.failures[name] = type(error).__name__
            return None

    def add_d1(name, builder):
        fitted = attempt(name, builder)
        if fitted is None:
            return
        fits.d1[name] = fitted
        fits.selection[name] = fitted.params
        fits.validation_logloss[name] = fitted.info["validation_multi_logloss"]

    for name in design.D1_SETS:
        add_d1(name, lambda n=name: fitters.fit_d1(train, validation, columns[n], settings))
    for name in design.SEED_SETS:
        for seed in design.SEEDS[1:]:
            add_d1(design.seeded_name(name, seed),
                   lambda n=name, s=seed: fitters.fit_d1(train, validation, columns[n], settings, seed=s))
    if design.BASE in fits.d1:
        config = fitters.config_of(fits.d1[design.BASE].params)
        for name in design.FIXED_HP_SETS:
            add_d1(design.fixed_hp_name(name),
                   lambda n=name: fitters.fit_d1(train, validation, columns[n], settings, config=config))
    for name in design.D0_SETS:
        for k in events:
            fit = attempt(f"D0:{name}:K{k}", lambda n=name, k=k: learners.fit_t1(
                train, validation, columns[n], f"y{k}", wave12.wave8_settings(settings)))
            if fit is not None:
                fits.d0.setdefault(name, {})[k] = fit.predict
                fits.selection[f"D0:{name}:K{k}"] = fit.params
    for variant, (mu_set, sigma_set) in design.D4_VARIANTS.items():
        fitted = attempt(D4_PREFIX + variant, lambda m=mu_set, s=sigma_set: fitters.fit_d4(
            train, validation, columns[m], columns[s], settings, origin))
        if fitted is None:
            continue
        multiplier, scores = forms.select_multiplier(fitted.proba, validation, thresholds, settings.multipliers)
        fits.d4[variant] = (fitted, multiplier)
        fits.selection[D4_PREFIX + variant] = {**fitted.params, "multiplier": multiplier,
                                               "validation_rps_by_multiplier": scores}
    for name, fitted in fits.d1.items():
        fits.validation_rps[name] = _validation_rps(fitted.proba, validation, thresholds)
    for variant, (fitted, multiplier) in fits.d4.items():
        fits.validation_rps[D4_PREFIX + variant] = _validation_rps(
            lambda f, fitted=fitted, m=multiplier: fitted.proba(f, m), validation, thresholds)
    return fits


def check_wave12(fits: Fits, thresholds, references: dict) -> dict:
    """The base D1 and D4 and the F4 D1 must reproduce Wave 12's ``tune`` (validation RPS, 1e-9); stops otherwise."""
    primary, f4 = references["primary"], references["f4"]
    if list(primary["retained_thresholds"]) != list(thresholds):
        raise ReproductionError("the threshold set differs from the Wave 12 tune run")
    pairs = {design.BASE: primary["validation_rps"]["D1"], D4_PREFIX + design.D4_BASE: primary["validation_rps"]["D4"],
             design.F4_BASE: f4["validation_rps"]["D1"]}
    out = {}
    for name, expected in pairs.items():
        if name not in fits.validation_rps:
            raise ReproductionError(f"{name} did not fit, so it cannot be checked against Wave 12")
        out[name] = abs(fits.validation_rps[name] - expected)
        if out[name] > TOLERANCE:
            raise ReproductionError(f"{name} does not reproduce the Wave 12 validation RPS")
    return out


# -------------------------------------------------------------------------------------------------------- tune
def tune(loaded: Loaded, settings: Settings, thresholds, events, references: dict) -> dict:
    """Validation-only selections for every model; ``test`` rows are dropped before any fit."""
    frame = prepare(loaded.panel)
    frame = frame[frame["split"].isin(("train", "validation"))]
    origin = pd.Timestamp(design.SPLITS["train"][0])
    fits = fit_models(frame, loaded.fams, settings, thresholds, events, origin)
    reproduced = check_wave12(fits, thresholds, references)
    return {"retained_thresholds": list(thresholds), "retained_events": list(events), "selection": fits.selection,
            "validation_rps": fits.validation_rps, "validation_logloss": fits.validation_logloss,
            "failures": fits.failures, "wave12_reproduction_abs_difference": reproduced}


# ---------------------------------------------------------------------------------------------------- evaluate
def _season(dates) -> np.ndarray:
    return pd.to_datetime(pd.Series(dates)).dt.month.isin(design.SEASON_MONTHS).to_numpy()


def _stratified(name, mask, test, losses_a, losses_b, origin, settings) -> dict:
    rows = np.flatnonzero(mask)
    if len(np.unique(test["participant_id"].to_numpy()[rows])) < design.MINIMUM_CONTRIBUTORS:
        return {"suppressed": True}
    bootstrap = evaluate.RowLossBootstrap(test["date"].iloc[rows], origin)
    counts = bootstrap.counts(settings.secondary_reps, rng_for(settings, "season", name))
    return {"rows": int(len(rows)), **bootstrap.compare(losses_a[rows], losses_b[rows], counts)}


def _compare_all(pairs, losses, bootstrap, counts) -> dict:
    return {f"rps: {a} vs {b}": bootstrap.compare(losses[a], losses[b], counts)
            for a, b in pairs if a in losses and b in losses}


def evaluate_run(loaded: Loaded, settings: Settings, tune_record: dict) -> tuple[dict, dict]:
    """Score the test rows; returns the aggregate report and the private arrays (class probabilities and keys)."""
    thresholds, events = list(tune_record["retained_thresholds"]), list(tune_record["retained_events"])
    frame = prepare(loaded.panel)
    origin = pd.Timestamp(design.SPLITS["train"][0])
    fits = fit_models(frame, loaded.fams, settings, thresholds, events, origin)
    for name, value in tune_record["validation_rps"].items():
        if name not in fits.validation_rps or abs(fits.validation_rps[name] - value) > TOLERANCE:
            raise ReproductionError("the fits did not reproduce the tune run")
    parts = split_frames(frame)
    train, validation, test = parts["train"], parts["validation"], parts["test"]
    if test["participant_id"].nunique() < design.MINIMUM_CONTRIBUTORS:
        raise RuntimeError("the test split has fewer than 10 contributors")
    observed = test["cls"].to_numpy()
    persons = test["participant_id"].to_numpy()
    report = {"retained_thresholds": thresholds, "retained_events": events, "selection": fits.selection,
              "failures": dict(fits.failures), "models": {}, "primary": {}, "descriptive": {},
              "test_rows": int(len(test)), "test_persons": int(test["participant_id"].nunique())}
    bootstrap = evaluate.RowLossBootstrap(test["date"], origin)
    primary_counts = bootstrap.counts(settings.primary_reps, rng_for(settings, "primary"))
    secondary_counts = bootstrap.counts(settings.secondary_reps, rng_for(settings, "secondary"))

    # class probabilities of every distribution model (a model with invalid output is recorded as failed, not retried)
    sources = {**{name: fitted.proba for name, fitted in fits.d1.items()},
               **{D4_PREFIX + v: (lambda f, fitted=fitted, m=m: fitted.proba(f, m)) for v, (fitted, m) in fits.d4.items()}}
    p_test, p_val, losses = {}, {}, {}
    for name, predict in sources.items():
        try:
            p_test[name], p_val[name] = predict(test), predict(validation)
            bins.check_proba(p_test[name])
            bins.check_proba(p_val[name])
        except Exception as error:
            report["failures"][name] = type(error).__name__
            p_test.pop(name, None)
            p_val.pop(name, None)
            continue
        losses[name] = scoring.rps_rows(p_test[name], observed, thresholds)
    arrays = {"participant_id": persons.astype(str),
              "date": pd.to_datetime(test["date"]).dt.strftime("%Y-%m-%d").to_numpy(dtype=str), "observed_class": observed}
    for name in design.D1_SETS:
        if name in p_test:
            arrays[f"proba_{name}"] = p_test[name].astype(np.float32)
            report["models"][name] = wave12._distribution_report(
                name, p_test[name], p_val[name], test, validation, thresholds, settings, secondary_counts, bootstrap,
                rng_for(settings, "pit", name))
            report["models"][name]["test_rps"] = float(losses[name].mean())
    for name in (n for n in losses if n not in design.D1_SETS):
        report["models"][name] = {"test_rps": float(losses[name].mean())}

    # event scores: D1 sums and D0 direct, for the sets that have them
    score_test: dict = {}
    score_val: dict = {}
    for name in design.D1_SETS:
        if name in p_test:
            score_test[f"D1:{name}"] = {k: bins.exceed(p_test[name], k) for k in events}
            score_val[f"D1:{name}"] = {k: bins.exceed(p_val[name], k) for k in events}
    for name, by_k in fits.d0.items():
        score_test[f"D0:{name}"] = {k: predict(test) for k, predict in by_k.items()}
    onset: dict = {}                       # K -> (risk mask, evaluator, primary counts or None)
    for k in events:
        if k in on.THRESHOLDS:
            risk = on.at_risk(test, k)
            y = test[f"y{k}"].to_numpy()
            if int(y[risk].sum()) >= wave12.MINIMUM_ONSETS:
                onset[k] = (risk, evaluate.event_evaluator("onset", y[risk], test["date"][risk], origin))
    for name in ("A0", "A1"):
        if f"D1:{name}" in score_test:
            report["models"][name]["events"] = {
                f"ge{k}": wave12._event_reports(score_test[f"D1:{name}"][k], score_val[f"D1:{name}"][k], test, validation,
                                                k, float(train[f"y{k}"].mean())) for k in events}

    # ---- pre-registered primary family (Holm) and the reading rules
    base, real = design.BASE, design.REAL
    if base in losses and real in losses:
        family = {f"rps: {real} vs {base}": bootstrap.compare(losses[real], losses[base], primary_counts)}
        onset_counts = {}
        for k in design.EVENTS_PRIMARY:
            if k in onset and f"D1:{real}" in score_test and f"D1:{base}" in score_test:
                risk, auroc = onset[k]
                onset_counts[k] = auroc.counts(settings.primary_reps, rng_for(settings, "onset", k))
                family[f"onset K={k}: {real} vs {base}"] = auroc.compare(
                    score_test[f"D1:{real}"][k][risk], score_test[f"D1:{base}"][k][risk], onset_counts[k])
        report["primary"]["family"] = evaluate.add_holm(family)
        report["primary"]["holm_size"] = len(family)
        effect = rules.effect_size(bootstrap, losses[real], losses[base], primary_counts)
        report["primary"]["effect_size"] = effect
        # real environment against the placebos (descriptive, point estimates feed the reading rules)
        placebo_rps = {p: bootstrap.compare(losses[real], losses[p], secondary_counts)
                       for p in design.PLACEBOS if p in losses}
        report["descriptive"].update({f"rps: {real} vs {p}": cell for p, cell in placebo_rps.items()})
        verdicts = {"rps": rules.verdict(family[f"rps: {real} vs {base}"],
                                         [cell["delta"] for cell in placebo_rps.values()], higher_is_better=False)}
        for k in design.EVENTS_PRIMARY:
            key = f"onset K={k}: {real} vs {base}"
            if key in family:
                risk, auroc = onset[k]
                cells = {p: auroc.compare(score_test[f"D1:{real}"][k][risk], score_test[f"D1:{p}"][k][risk],
                                          auroc.counts(settings.secondary_reps, rng_for(settings, "placebo", k, p)))
                         for p in design.PLACEBOS if f"D1:{p}" in score_test}
                report["descriptive"].update({f"onset K={k}: D1 {real} vs {p}": cell for p, cell in cells.items()})
                verdicts[f"onset K={k}"] = rules.verdict(family[key], [c["delta"] for c in cells.values()],
                                                         higher_is_better=True)
        report["primary"]["verdicts"] = verdicts
        report["primary"]["overall_rps"] = rules.overall(verdicts["rps"], effect)
        floors = {name: rules.seed_floor({s: losses[design.seeded_name(name, s)].mean() for s in design.SEEDS
                                          if design.seeded_name(name, s) in losses}) for name in design.SEED_SETS
                  if all(design.seeded_name(name, s) in losses for s in design.SEEDS)}
        report["primary"]["seed_floor"] = floors
        if base in floors:
            report["primary"]["rps_within_seed_noise"] = rules.within_seed_noise(
                family[f"rps: {real} vs {base}"]["delta"], floors[base])

    # ---- descriptive comparisons
    d = report["descriptive"]
    pairs = [(design.ORACLE, real), (design.ORACLE, base), (design.F4_REAL, design.F4_BASE),
             *[(design.fixed_hp_name(n), base) for n in design.FIXED_HP_SETS],
             *[(design.fixed_hp_name(real), design.fixed_hp_name(p)) for p in design.PLACEBOS]]
    d.update(_compare_all(pairs, losses, bootstrap, secondary_counts))
    if design.F4_REAL in losses and design.F4_BASE in losses:
        d["effect_size: B1 vs B0"] = rules.effect_size(bootstrap, losses[design.F4_REAL], losses[design.F4_BASE],
                                                       secondary_counts)
    d4_base = D4_PREFIX + design.D4_BASE
    d.update(_compare_all([(D4_PREFIX + v, d4_base) for v in design.D4_VARIANTS if v != design.D4_BASE],
                          losses, bootstrap, secondary_counts))
    if base in p_test and real in p_test:                    # where in the distribution the environment acts
        for t in thresholds:
            a, b = scoring.rps_rows(p_test[real], observed, [t]), scoring.rps_rows(p_test[base], observed, [t])
            d[f"brier K'={t}: {real} vs {base}"] = bootstrap.compare(a, b, secondary_counts)
        in_season = _season(test["date"])
        d["season: months 6-9"] = _stratified("in", in_season, test, losses[real], losses[base], origin, settings)
        d["season: other months"] = _stratified("out", ~in_season, test, losses[real], losses[base], origin, settings)
    for k in events:                                          # event level, D1 sums and D0 direct (T_all Brier, onset AUROC)
        y = test[f"y{k}"].to_numpy()
        brier = evaluate.event_evaluator("all", y, test["date"], origin)
        for source in ("D1", "D0"):
            if k in score_test.get(f"{source}:{real}", {}) and k in score_test.get(f"{source}:{base}", {}):
                d[f"all K={k}: {source} {real} vs {base}"] = brier.compare(
                    score_test[f"{source}:{real}"][k], score_test[f"{source}:{base}"][k], secondary_counts)
        if k in onset and k in score_test.get(f"D0:{real}", {}):          # the D1 onset cells are in the primary block
            risk, auroc = onset[k]
            counts = auroc.counts(settings.secondary_reps, rng_for(settings, "onset-secondary", k))
            for other in (base, *design.PLACEBOS):
                if k in score_test.get(f"D0:{other}", {}):
                    d[f"onset K={k}: D0 {real} vs {other}"] = auroc.compare(
                        score_test[f"D0:{real}"][k][risk], score_test[f"D0:{other}"][k][risk], counts)
    return report, arrays
