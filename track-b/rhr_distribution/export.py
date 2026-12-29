"""Export Wave 12's D1 (multiclass LightGBM, 20 classes) as a ``risk-model.v2`` file for the cloud forecaster.

The format is the contract of ``docs/track-a/risk-distribution.md``: the booster's trees (only those up to the best
iteration) as parallel arrays, the 7 factor groups the explanation is computed over, up to 50 reference rows from
train, and the ``sg-v1`` feature parameters of the logistic exporter. ``x <= threshold`` goes left and NaN goes to the
``default_left`` side; for nodes whose LightGBM ``missing_type`` is ``None`` the NaN direction is precomputed as
``0.0 <= threshold`` (LightGBM replaces NaN by 0 there). ``Zero`` missing types and categorical splits are refused.

Synthetic model (safe to share; written under ``out/``, never overwritten)::

    PYTHONPATH=track-b python -m rhr_distribution.export model-synthetic [--out PATH]

Real model (authorized environment only; refits D1 exactly as ``tune`` did, checks the result against the ``tune``
record and writes only ``.private/runs/<run_id>/risk_model_v2.json``)::

    PYTHONPATH=. python -m rhr_distribution.export model-real --run-id risk-v2-001 --tune-run tune-001

A file from real data holds values derived from restricted data (reference rows are train feature rows); it stays
under ``.private/`` like every other real output.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

import numpy as np
import pandas as pd
from rhr_common import panels, runs
from rhr_common.garmin import personal_anomalies

from . import bins, design, forms, study
from .design import Settings

SCHEMA = "risk-model.v2"
FEATURE_SET = "sg-v1"
BEHAVIORS = ("steps", "sleep_hours", "stress")  # the behaviors of the `sg-v1` feature set, in the order of its columns
WINDOW_KEYS = ("baseline_days", "min_baseline_days", "behavior_days", "min_behavior_days")
MODEL_TYPE = "lgbm-multiclass"
REFERENCE_ROWS = 50
FEATURES = (*[f"dev{k}" for k in range(7)], "dev_mean7", "scale", *[f"wd{d}" for d in range(1, 7)],
            "g_steps", "g_steps_3d", "g_sleep_hours", "g_sleep_hours_3d", "g_stress", "g_stress_3d")
GROUPS = {"today": ["dev0"], "previous": [*(f"dev{k}" for k in range(1, 7)), "dev_mean7"], "variability": ["scale"],
          "weekday": [f"wd{d}" for d in range(1, 7)], "sleep": ["g_sleep_hours", "g_sleep_hours_3d"],
          "steps": ["g_steps", "g_steps_3d"], "stress": ["g_stress", "g_stress_3d"]}

PACKAGE_DIR = Path(__file__).resolve().parent
PRIVATE_ROOT = PACKAGE_DIR / ".private"
OUT_DIR = PACKAGE_DIR / "out"
SYNTHETIC_DESCRIPTION = ("Fitted on synthetic data by the Wave 12 exporter: it shows the format and the dashboard, "
                         "not a real forecast.")
REAL_DESCRIPTION = ("D1 of Wave 12: multiclass LightGBM over the 20 classes of the next-day RHR deviation, "
                    "S+G features, fitted on its train split.")
# a small model for the committed synthetic fixture
SYNTHETIC_SETTINGS = Settings(leaves=(7,), rates_multiclass=(0.1,), min_child=(20,), feature_fraction=(1.0,),
                              max_trees=12, patience=12, n_jobs=1)


# ------------------------------------------------------------------------------------------------ trees
def compress_tree(tree: dict, tree_class: int) -> dict:
    """One ``dump_model`` tree as parallel arrays (nodes numbered as LightGBM numbers them; leaf ``l`` is ``-1 - l``)."""
    root = tree["tree_structure"]
    if "split_index" not in root:                                   # a tree with a single leaf
        return {"class": tree_class, "split_feature": [], "threshold": [], "default_left": [], "left_child": [],
                "right_child": [], "leaf_value": [float(root["leaf_value"])]}
    nodes, leaves = {}, {}
    stack = [root]
    while stack:
        node = stack.pop()
        if "split_index" not in node:
            leaves[node["leaf_index"]] = float(node["leaf_value"])
            continue
        if node["decision_type"] != "<=":
            raise ValueError(f"unsupported split type {node['decision_type']!r}: only numerical splits are exported")
        if node["missing_type"] not in ("NaN", "None"):
            raise ValueError(f"unsupported missing type {node['missing_type']!r}")
        threshold = float(node["threshold"])
        if not np.isfinite(threshold):
            raise ValueError("a split threshold is not finite")
        # missing_type None: LightGBM turns NaN into 0.0 before comparing, whatever default_left says
        left = bool(node["default_left"]) if node["missing_type"] == "NaN" else 0.0 <= threshold
        nodes[node["split_index"]] = (int(node["split_feature"]), threshold, int(left), node["left_child"],
                                      node["right_child"])
        stack.extend((node["left_child"], node["right_child"]))

    def child(node: dict) -> int:
        return node["split_index"] if "split_index" in node else -1 - node["leaf_index"]
    order = sorted(nodes)
    if order != list(range(len(order))) or sorted(leaves) != list(range(len(order) + 1)):
        raise ValueError("unexpected node numbering in the LightGBM dump")
    return {"class": tree_class, "split_feature": [nodes[i][0] for i in order],
            "threshold": [nodes[i][1] for i in order], "default_left": [nodes[i][2] for i in order],
            "left_child": [child(nodes[i][3]) for i in order], "right_child": [child(nodes[i][4]) for i in order],
            "leaf_value": [leaves[i] for i in range(len(leaves))]}


def serialize_booster(booster, best_iteration: int, features: list[str], groups: dict, reference_rows: list[dict],
                      feature_params: dict, model_id: str, model_version: str, description: str) -> dict:
    """The ``risk-model.v2`` dict of a fitted multiclass booster (trees of the first ``best_iteration`` rounds)."""
    n_class = bins.N_CLASSES
    if best_iteration < 1:
        raise ValueError("best_iteration must be at least 1")
    dump = booster.dump_model(num_iteration=best_iteration)
    if dump["num_class"] != n_class or dump["objective"].split()[0] != "multiclass":
        raise ValueError(f"the booster is not a {n_class}-class multiclass model")
    if dump["max_feature_idx"] + 1 != len(features):       # fitted on a bare matrix: the names are the caller's
        raise ValueError("the booster has a different number of features than the exported names")
    infos = dump["tree_info"]
    if len(infos) != best_iteration * n_class:
        raise ValueError("the dump does not hold exactly best_iteration rounds of trees")
    trees = [compress_tree(info, i % n_class) for i, info in enumerate(infos)]   # class cycles within a round
    artifact = {"schema": SCHEMA, "model_id": model_id, "model_version": model_version, "description": description,
                "feature_set": FEATURE_SET, "feature_params": feature_params,
                "distribution": {"classes": n_class, "low": bins.LOW, "high": bins.HIGH},
                "groups": {name: list(members) for name, members in groups.items()},
                "reference": {"rows": reference_rows},
                "model": {"type": MODEL_TYPE, "payload": {"n_class": n_class, "features": list(features),
                                                          "trees": trees}}}
    validate(artifact)
    return artifact


def validate(artifact: dict) -> None:
    """Fail loudly on anything the cloud would reject: groups, reference rows, class count, tree indices, finiteness."""
    if artifact.get("schema") != SCHEMA:
        raise ValueError("wrong schema")
    payload = artifact["model"]["payload"]
    features = payload["features"]
    if len(set(features)) != len(features):
        raise ValueError("duplicate feature names")
    if artifact["distribution"] != {"classes": bins.N_CLASSES, "low": bins.LOW, "high": bins.HIGH}:
        raise ValueError("unexpected class coordinates")
    if artifact["model"]["type"] != MODEL_TYPE or payload["n_class"] != bins.N_CLASSES:
        raise ValueError("the model is not a 20-class LightGBM multiclass model")
    members = [name for group in artifact["groups"].values() for name in group]
    if sorted(members) != sorted(features):
        raise ValueError("the groups must be disjoint and cover exactly the model's features")
    rows = artifact["reference"]["rows"]
    if not 1 <= len(rows) <= REFERENCE_ROWS:
        raise ValueError(f"reference.rows must hold 1 to {REFERENCE_ROWS} rows")
    for row in rows:
        if set(row) != set(features):
            raise ValueError("a reference row does not hold exactly the model's features")
    seen = [0] * bins.N_CLASSES
    for tree in payload["trees"]:
        if not 0 <= tree["class"] < bins.N_CLASSES:
            raise ValueError("tree class out of range")
        seen[tree["class"]] += 1
        n = len(tree["split_feature"])
        arrays = ("threshold", "default_left", "left_child", "right_child")
        if any(len(tree[key]) != n for key in arrays) or len(tree["leaf_value"]) != n + 1:
            raise ValueError("inconsistent tree arrays")
        if any(not 0 <= f < len(features) for f in tree["split_feature"]):
            raise ValueError("a tree splits on an unknown feature index")
        for child in (*tree["left_child"], *tree["right_child"]):
            if not (child < n if child >= 0 else -1 - child <= n):
                raise ValueError("a tree child points outside the tree")
    if len(set(seen)) != 1 or seen[0] < 1:
        raise ValueError("every class needs the same, positive number of trees")
    json.dumps(artifact, allow_nan=False)           # a non-finite threshold or leaf must fail here, not in the cloud


# ------------------------------------------------------------------------------------- reference evaluator
def evaluate(artifact: dict, rows: np.ndarray) -> np.ndarray:
    """Reference evaluator of the format (used by the tests to pin the cloud contract): softmax of the leaf sums."""
    payload = artifact["model"]["payload"]
    scores = np.zeros((len(rows), payload["n_class"]))
    for tree in payload["trees"]:
        if not tree["split_feature"]:
            scores[:, tree["class"]] += tree["leaf_value"][0]
            continue
        for r, row in enumerate(rows):
            node = 0
            while node >= 0:
                x = row[tree["split_feature"][node]]
                left = tree["default_left"][node] == 1 if np.isnan(x) else x <= tree["threshold"][node]
                node = tree["left_child"][node] if left else tree["right_child"][node]
            scores[r, tree["class"]] += tree["leaf_value"][-1 - node]
    scores -= scores.max(axis=1, keepdims=True)
    exp = np.exp(scores)
    return exp / exp.sum(axis=1, keepdims=True)


# ------------------------------------------------------------------------------------------------ inputs
def reference_rows(train: pd.DataFrame, columns: list[str], seed: int, count: int = REFERENCE_ROWS) -> list[dict]:
    """Up to ``count`` train feature rows drawn without replacement with a fixed seed (NaN becomes ``null``)."""
    take = np.sort(np.random.default_rng(seed).choice(len(train), size=min(count, len(train)), replace=False))
    values = train[columns].to_numpy(dtype=float)[take]
    return [{c: (None if np.isnan(v) else float(v)) for c, v in zip(columns, row)} for row in values]


def feature_params(garmin: pd.DataFrame, train_end: pd.Timestamp, settings: Settings | None = None) -> dict:
    """The ``sg-v1`` feature parameters: the windows of ``settings`` (Wave 12's by default) and the behavior scales of
    this train, which are computed with the same behavior window the model is served with."""
    settings = settings or Settings()
    _, scales = personal_anomalies(garmin, train_end, settings.behavior_days, settings.min_behavior_days)
    unusable = sorted(v for v in BEHAVIORS if scales.get(v) is None or not np.isfinite(scales[v]) or not scales[v] > 0)
    if unusable:
        raise ValueError(f"no usable training scale for {unusable}")
    spec = {key: getattr(settings, key) for key in WINDOW_KEYS}
    return {"spec": spec, "behavior_scales": {v: float(scales[v]) for v in BEHAVIORS}}


def fit_d1_booster(train: pd.DataFrame, validation: pd.DataFrame, columns: list[str], settings: Settings):
    """D1 exactly as ``forms.fit_d1`` fits it, but returning the booster: ``(booster, best iteration, config)``."""
    x_t, x_v = train[columns].to_numpy(dtype=float), validation[columns].to_numpy(dtype=float)
    booster, _, trees, config = forms.lgb_search(
        x_t, bins.classes_of(train["delta"]), x_v, bins.classes_of(validation["delta"]),
        forms.configs(settings, settings.rates_multiclass), "multiclass", settings, num_class=bins.N_CLASSES)
    return booster, trees, config


def build_artifact(frame: pd.DataFrame, columns: list[str], settings: Settings, garmin: pd.DataFrame, train_end,
                   *, model_id: str, model_version: str, description: str, tune_record: dict | None = None) -> dict:
    """Fit D1 on the train rows of ``frame`` (``study.prepare``d, with ``split``) and serialize it.

    ``tune_record`` (the record of ``tune``) makes the refit prove it is the same model: the same tree count and
    hyper-parameters, else ``RuntimeError``."""
    if sorted(columns) != sorted(FEATURES):
        raise ValueError("the model must use exactly the 21 features of sg-v1")
    train = frame[frame["split"] == "train"].reset_index(drop=True)
    validation = frame[frame["split"] == "validation"].reset_index(drop=True)
    booster, trees, config = fit_d1_booster(train, validation, columns, settings)
    if tune_record is not None:
        recorded = tune_record["selection"]["D1"]
        if recorded["n_trees"] != trees or any(recorded[k] != config[k] for k in config):
            raise RuntimeError("the D1 refit does not reproduce the tune run")
    return serialize_booster(booster, trees, columns, GROUPS, reference_rows(train, columns, settings.seed),
                             feature_params(garmin, pd.Timestamp(train_end), settings), model_id, model_version,
                             description)


# ------------------------------------------------------------------------------------------------ outputs
def _write_exclusive(path: Path, artifact: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)       # FileExistsError on overwrite
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump(artifact, stream, indent=1, allow_nan=False)
        stream.write("\n")
    return path


def build_synthetic(out: Path | None = None, model_id: str = "lgbm-d1-synthetic", model_version: str = "synthetic") -> Path:
    from rhr_common.synthetic import world

    garmin, mapping, air = world(n_people=24)
    frame = study.prepare(panels.labelled_panel(garmin, mapping, air))
    sets = panels.feature_sets(frame)
    artifact = build_artifact(frame, sets["S"] + sets["G"], SYNTHETIC_SETTINGS, garmin, panels.TRAIN_END, model_id=model_id,
                              model_version=model_version, description=SYNTHETIC_DESCRIPTION)
    return _write_exclusive(Path(out) if out else OUT_DIR / "risk_model_v2_synthetic.json", artifact)


def load_real(inputs_dir: Path, splits: dict = design.SPLITS):
    """``(loaded panel, Garmin table)`` of the Wave 12 inputs."""

    inputs = panels.load_inputs(inputs_dir)
    return study.loaded_from_inputs(inputs, splits), inputs.garmin


def build_real(run_id: str, tune_run: str, *, inputs_dir: Path | None = None, root: Path = PRIVATE_ROOT,
               loader=load_real, settings: Settings | None = None, model_id: str = "lgbm-d1",
               model_version: str | None = None, check_inputs: bool = True, protocol: Path | None = None,
               splits: dict = design.SPLITS, package_dir: Path = PACKAGE_DIR) -> Path:
    """Refit D1 as ``tune`` did (checked against ``tune_run``) and write ``risk_model_v2.json`` into a new private run."""
    from . import run as wave12

    os.umask(0o077)
    settings = settings or Settings()
    inputs_dir = Path(inputs_dir) if inputs_dir else wave12.DEFAULT_INPUTS
    protocol = Path(protocol) if protocol else wave12.PROTOCOL
    wave12.require_frozen(protocol)
    tune_dir = wave12._completed_run(tune_run, root)
    tune_record = wave12._read_json(tune_dir / "tune.json")
    if tune_record.get("features") != settings.features:
        raise ValueError("the tune run used a different feature set")
    tuned = wave12._read_json(tune_dir / "run.json").get("settings", {})   # runs before the windows existed: Wave 12's
    if any(tuned.get(key, getattr(Settings(), key)) != getattr(settings, key) for key in WINDOW_KEYS):
        raise ValueError("the tune run used different feature windows")
    details = {"command": "export-risk-model-real", "seed": settings.seed, "splits": splits, "tune_run": tune_run,
               "model_id": model_id, "model_version": model_version or run_id, "schema": SCHEMA,
               "reference_sha256": {"tune.json": runs.sha256_file(tune_dir / "tune.json")},
               "protocol_sha256": runs.sha256_file(protocol)}
    if check_inputs:
        details["inputs_manifest"] = wave12.require_complete_inputs(inputs_dir)
    details["input_sha256"] = wave12._hashes(inputs_dir) if inputs_dir.is_dir() else {}
    details["imported_sources"] = wave12.imported_sources((*wave12.IMPORTED, "rhr_distribution"))  # the fit is here
    run_dir = runs.new_run_directory(run_id, root)
    runs.start_run(run_dir, details, package_dir)
    try:
        loaded, garmin = loader(inputs_dir, splits)
        frame = study.prepare(loaded.panel)
        frame = frame[frame["split"].isin(("train", "validation"))]
        artifact = build_artifact(frame, study.columns_of(loaded.fams, settings.features), settings, garmin,
                                  splits["train"][1], model_id=model_id, model_version=model_version or run_id,
                                  description=REAL_DESCRIPTION, tune_record=tune_record)
        path = runs.write_private_json(run_dir, "risk_model_v2.json", artifact, root)
        runs.finish_run(run_dir, "complete", {"artifact_sha256": runs.sha256_file(path)})
    except Exception as error:  # record the type only; messages can carry restricted values
        runs.finish_run(run_dir, "failed", {"exception_type": type(error).__name__})
        raise
    return path


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="mode", required=True)
    synthetic = sub.add_parser("model-synthetic", help="a model file fitted on synthetic data (safe to share)")
    synthetic.add_argument("--out", type=Path, help=f"default: {OUT_DIR.name}/risk_model_v2_synthetic.json; never overwritten")
    real = sub.add_parser("model-real", help="a model file fitted on the research data (restricted; .private/ only)")
    real.add_argument("--run-id", required=True)
    real.add_argument("--tune-run", default="tune-001")
    real.add_argument("--inputs", type=Path, default=None)
    real.add_argument("--model-id", default="lgbm-d1", help="what the dashboard's model variable shows")
    real.add_argument("--model-version", help="default: the run id")
    args = parser.parse_args(argv)
    if args.mode == "model-synthetic":
        print(json.dumps({"model_file": str(build_synthetic(args.out))}))
        return 0
    path = build_real(args.run_id, args.tune_run, inputs_dir=args.inputs, model_id=args.model_id,
                      model_version=args.model_version)
    print(json.dumps({"model_file": str(path)}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
