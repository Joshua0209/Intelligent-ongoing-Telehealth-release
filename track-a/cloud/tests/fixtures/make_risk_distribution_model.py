"""Regenerate risk_distribution_model.json and risk_distribution_parity.json: a small `risk-model.v2` file and what
LightGBM itself predicts for some feature rows.

Run from the repository root (it needs numpy and lightgbm, which the cloud package's tests do not):

    PYTHONPATH=track-a/cloud uv run --no-project --with numpy --with lightgbm python \
        track-a/cloud/tests/fixtures/make_risk_distribution_model.py

The model is fitted on synthetic feature rows and serialised here, by a few lines of its own that follow
docs/track-a/risk-distribution.md and not the research's export tool, so that tests/test_risk_distribution.py compares
two independent readings of the format. Nothing in it comes from a real participant.
"""

from __future__ import annotations

import json
from pathlib import Path

import lightgbm as lgb
import numpy as np

from telehealth_cloud.risk.features import StateBehaviorFeatures

HERE = Path(__file__).parent
MODEL_OUT = HERE / "risk_distribution_model.json"
PARITY_OUT = HERE / "risk_distribution_parity.json"
CLASSES, ROUNDS = 20, 12
NAMES = StateBehaviorFeatures.names
GROUPS = {
    "today": ["dev0"],
    "previous": [*(f"dev{k}" for k in range(1, 7)), "dev_mean7"],
    "variability": ["scale"],
    "weekday": [f"wd{d}" for d in range(1, 7)],
    "sleep": ["g_sleep_hours", "g_sleep_hours_3d"],
    "steps": ["g_steps", "g_steps_3d"],
    "stress": ["g_stress", "g_stress_3d"],
}
BEHAVIOR_SCALES = {"steps": 1063.0528873242731, "sleep_hours": 0.8332097297905194, "stress": 6.809477568242739}


def synthetic_rows(rng: np.random.Generator, n: int) -> tuple[np.ndarray, np.ndarray]:
    """Feature rows in the order of `NAMES` (NaN where a value is missing) and the class of the next day."""
    columns = {}
    dev = rng.normal(0.0, 1.6, size=(n, 7))
    dev[:, 1:][rng.random((n, 6)) < 0.08] = np.nan  # a missing lag; today (dev0) is never missing
    for k in range(7):
        columns[f"dev{k}"] = dev[:, k]
    known = ~np.isnan(dev)
    mean7 = np.where(known.sum(axis=1) >= 4, np.nansum(dev, axis=1) / np.maximum(known.sum(axis=1), 1), np.nan)
    columns["dev_mean7"] = mean7
    columns["scale"] = np.maximum(1.0, np.abs(rng.normal(1.6, 1.0, size=n)))
    weekday = rng.integers(0, 7, size=n)
    for d in range(1, 7):
        columns[f"wd{d}"] = (weekday == d).astype(float)
    for variable in ("steps", "sleep_hours", "stress"):
        today = rng.normal(0.0, 1.0, size=n)
        smooth = 0.6 * today + rng.normal(0.0, 0.5, size=n)
        today[rng.random(n) < 0.25] = np.nan
        smooth[rng.random(n) < 0.3] = np.nan
        columns[f"g_{variable}"], columns[f"g_{variable}_3d"] = today, smooth
    x = np.round(np.column_stack([columns[name] for name in NAMES]), 6)
    f = {name: np.nan_to_num(x[:, i]) for i, name in enumerate(NAMES)}
    delta = (
        0.45 * f["dev0"] + 0.5 * f["dev_mean7"] - 0.3 * f["g_sleep_hours"] + 0.4 * f["g_stress_3d"]
        + 0.5 * (f["wd5"] - f["wd2"]) + f["scale"] * rng.standard_t(3, size=n) * 1.3
    )  # fmt: skip
    label = np.clip(np.floor(delta), -10, 9).astype(int) + 10
    for missing in sorted(set(range(CLASSES)) - set(label)):  # every class has to be seen
        label[rng.integers(0, n)] = missing
    return x, label


def flatten(tree_structure: dict, features: int) -> dict:
    """One LightGBM tree of `dump_model` as the parallel arrays of the format."""
    if "split_index" not in tree_structure:
        return {"split_feature": [], "threshold": [], "default_left": [], "left_child": [], "right_child": [],
                "leaf_value": [tree_structure["leaf_value"]]}  # fmt: skip
    nodes: dict[int, dict] = {}
    leaves: dict[int, float] = {}

    def child(node: dict) -> int:
        if "split_index" in node:
            walk(node)
            return node["split_index"]
        leaves[node["leaf_index"]] = node["leaf_value"]
        return -1 - node["leaf_index"]

    def walk(node: dict) -> None:
        if node["decision_type"] != "<=" or node["missing_type"] == "Zero":
            raise ValueError("a categorical or zero-as-missing split cannot be exported")
        threshold = float(node["threshold"])
        # A node that treats a missing value as no value sends it as the 0.0 it becomes.
        default_left = node["default_left"] if node["missing_type"] == "NaN" else 0.0 <= threshold
        assert 0 <= node["split_feature"] < features
        nodes[node["split_index"]] = {
            "split_feature": node["split_feature"], "threshold": threshold, "default_left": int(default_left),
            "left_child": child(node["left_child"]), "right_child": child(node["right_child"]),
        }  # fmt: skip

    walk(tree_structure)
    order = sorted(nodes)
    assert order == list(range(len(order))) and sorted(leaves) == list(range(len(order) + 1))
    return {
        "split_feature": [nodes[i]["split_feature"] for i in order],
        "threshold": [nodes[i]["threshold"] for i in order],
        "default_left": [nodes[i]["default_left"] for i in order],
        "left_child": [nodes[i]["left_child"] for i in order],
        "right_child": [nodes[i]["right_child"] for i in order],
        "leaf_value": [leaves[i] for i in range(len(order) + 1)],
    }


def main() -> None:
    rng = np.random.default_rng(20260101)
    x, label = synthetic_rows(rng, 1600)
    params = {
        "objective": "multiclass", "num_class": CLASSES, "num_leaves": 7, "learning_rate": 0.12, "min_data_in_leaf": 12,
        "feature_fraction": 0.9, "bagging_fraction": 1.0, "seed": 7, "deterministic": True, "num_threads": 1,
        "force_row_wise": True, "verbose": -1,
    }  # fmt: skip
    booster = lgb.train(params, lgb.Dataset(x, label=label, feature_name=list(NAMES)), num_boost_round=ROUNDS)
    dump = booster.dump_model()
    assert len(dump["tree_info"]) == ROUNDS * CLASSES
    trees = [{"class": i % CLASSES, **flatten(info["tree_structure"], len(NAMES))} for i, info in enumerate(dump["tree_info"])]

    reference = x[rng.choice(len(x), size=50, replace=False)]
    reference_rows = [{name: None if np.isnan(v) else float(v) for name, v in zip(NAMES, row)} for row in reference]
    artifact = {
        "schema": "risk-model.v2",
        "model_id": "lgbm-d1-synthetic",
        "model_version": "synthetic",
        "description": "Fitted on synthetic data by tests/fixtures/make_risk_distribution_model.py: it shows the format, not a real forecast.",
        "feature_set": "sg-v1",
        "feature_params": StateBehaviorFeatures(behavior_scales=BEHAVIOR_SCALES).params,
        "distribution": {"classes": CLASSES, "low": -10, "high": 9},
        "groups": GROUPS,
        "reference": {"rows": reference_rows},
        "model": {"type": "lgbm-multiclass", "payload": {"n_class": CLASSES, "features": list(NAMES), "trees": trees}},
    }
    MODEL_OUT.write_text(json.dumps(artifact, separators=(",", ":")) + "\n")

    # Rows of training data, rows with every kind of missing value, and extremes; all in the precision they are stored in.
    held_out, _ = synthetic_rows(np.random.default_rng(99), 40)
    odd = np.round(held_out[:10].copy(), 6)
    odd[0, :] = np.nan
    odd[1, : len(NAMES) // 2] = np.nan
    odd[2, :] = 0.0
    odd[3, :] = 50.0
    odd[4, :] = -50.0
    odd[5, 0] = np.nan  # dev0 is never missing in training: the tree treats the missing value as 0.0
    rows = np.vstack([held_out, odd, x[:10]])
    probabilities = booster.predict(rows)
    parity = {
        "features": list(NAMES),
        "rows": [[None if np.isnan(v) else float(v) for v in row] for row in rows],
        "probabilities": probabilities.tolist(),
    }
    PARITY_OUT.write_text(json.dumps(parity, separators=(",", ":")) + "\n")
    print(f"wrote {MODEL_OUT.name} ({MODEL_OUT.stat().st_size} bytes), {PARITY_OUT.name} ({PARITY_OUT.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
