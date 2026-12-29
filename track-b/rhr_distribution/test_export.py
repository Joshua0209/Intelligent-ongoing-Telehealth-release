"""``risk-model.v2`` export: tree encoding parity with LightGBM, validation, and the private run lifecycle (synthetic)."""
from __future__ import annotations

import copy
import json
import tempfile
import unittest
from dataclasses import asdict, replace
from pathlib import Path

import numpy as np
import pandas as pd
from rhr_common import panels
from rhr_common.synthetic import world

from rhr_distribution import bins, export, study

FROZEN = "# Protocol\n\n> **Status**: **Frozen v1.0 (test)**.\n"


class Fixture(unittest.TestCase):
    """One synthetic D1 fit on the Wave 5 splits (the synthetic panel ends before the Wave 12 validation period)."""

    @classmethod
    def setUpClass(cls):
        cls.garmin, mapping, air = world(n_people=24)
        cls.frame = study.prepare(panels.labelled_panel(cls.garmin, mapping, air))
        sets = panels.feature_sets(cls.frame)
        cls.columns = sets["S"] + sets["G"]
        cls.settings = export.SYNTHETIC_SETTINGS
        cls.train = cls.frame[cls.frame["split"] == "train"].reset_index(drop=True)
        validation = cls.frame[cls.frame["split"] == "validation"].reset_index(drop=True)
        cls.booster, cls.trees, cls.config = export.fit_d1_booster(cls.train, validation, cls.columns, cls.settings)
        cls.artifact = export.build_artifact(cls.frame, cls.columns, cls.settings, cls.garmin, panels.TRAIN_END,
                                             model_id="m", model_version="v", description="d")


class Parity(Fixture):
    def random_rows(self, n: int = 300) -> np.ndarray:
        """Rows from the data's range with NaNs in every column, so ``None`` and ``NaN`` missing types are both hit."""
        rng = np.random.default_rng(5)
        data = self.train[self.columns].to_numpy(dtype=float)
        low, high = np.nanmin(data, axis=0), np.nanmax(data, axis=0)
        rows = rng.uniform(low - 0.1 * (high - low), high + 0.1 * (high - low), size=(n, len(self.columns)))
        rows[rng.random(rows.shape) < 0.25] = np.nan
        rows[:5] = np.nan
        rows[5:10] = data[:5]                       # real rows, including their own NaNs
        rows[10:20, :] = np.round(rows[10:20, :])   # ties with thresholds are possible on the integer grid
        return rows

    def test_evaluator_matches_lightgbm_to_1e9(self):
        rows = self.random_rows()
        expected = self.booster.predict(rows, num_iteration=self.trees)
        self.assertLessEqual(np.abs(export.evaluate(self.artifact, rows) - expected).max(), 1e-9)

    def test_the_fixture_exercises_both_missing_types_and_only_best_iteration_trees(self):
        dump = self.booster.dump_model(num_iteration=self.trees)
        kinds = set()

        def walk(node):
            if "split_index" in node:
                kinds.add(node["missing_type"])
                walk(node["left_child"])
                walk(node["right_child"])
        for info in dump["tree_info"]:
            walk(info["tree_structure"])
        self.assertEqual(kinds, {"NaN", "None"})
        trees = self.artifact["model"]["payload"]["trees"]
        self.assertEqual(len(trees), self.trees * bins.N_CLASSES)
        self.assertEqual([t["class"] for t in trees[:bins.N_CLASSES]], list(range(bins.N_CLASSES)))

    def test_missing_type_none_precomputes_the_nan_direction(self):
        """A feature with no NaN in train has no missing handling in LightGBM: NaN acts as 0.0."""
        import lightgbm as lgb
        rng = np.random.default_rng(1)
        x = rng.normal(size=(600, 2))
        y = rng.integers(0, bins.N_CLASSES, 600)
        booster = lgb.train({"objective": "multiclass", "num_class": bins.N_CLASSES, "num_leaves": 4, "verbose": -1,
                             "min_data_in_leaf": 5, "deterministic": True, "num_threads": 1}, lgb.Dataset(x, label=y),
                            num_boost_round=3)
        artifact = export.serialize_booster(booster, 3, ["a", "b"], {"g": ["a", "b"]}, [{"a": 0.0, "b": 1.0}], {}, "m",
                                            "v", "d")
        trees = artifact["model"]["payload"]["trees"]
        self.assertTrue(any(f for t in trees for f in t["split_feature"]))
        for t in trees:
            for threshold, left in zip(t["threshold"], t["default_left"]):
                self.assertEqual(left, int(0.0 <= threshold))
        rows = np.where(rng.random((200, 2)) < 0.4, np.nan, rng.normal(size=(200, 2)))
        self.assertLessEqual(np.abs(export.evaluate(artifact, rows) - booster.predict(rows)).max(), 1e-9)


class TreeEncoding(unittest.TestCase):
    @staticmethod
    def node(index, feature, threshold, left, right, missing="NaN", default_left=True, decision="<="):
        return {"split_index": index, "split_feature": feature, "threshold": threshold, "decision_type": decision,
                "default_left": default_left, "missing_type": missing, "left_child": left, "right_child": right}

    def test_children_and_leaves_are_encoded_as_in_the_contract(self):
        leaf = lambda i, v: {"leaf_index": i, "leaf_value": v}  # noqa: E731
        tree = {"tree_structure": self.node(0, 3, 1.5, self.node(1, 5, -0.2, leaf(0, 0.1), leaf(1, 0.2), "None"),
                                            leaf(2, 0.3), default_left=False)}
        encoded = export.compress_tree(tree, 7)
        self.assertEqual(encoded, {"class": 7, "split_feature": [3, 5], "threshold": [1.5, -0.2],
                                   "default_left": [0, 0], "left_child": [1, -1], "right_child": [-3, -2],
                                   "leaf_value": [0.1, 0.2, 0.3]})

    def test_a_single_leaf_tree_has_no_splits(self):
        encoded = export.compress_tree({"tree_structure": {"leaf_value": 0.25}}, 2)
        self.assertEqual(encoded["split_feature"], [])
        self.assertEqual(encoded["leaf_value"], [0.25])
        artifact = {"model": {"payload": {"n_class": 3, "trees": [encoded, {**encoded, "class": 1, "leaf_value": [0.0]}]}}}
        scores = np.exp([0.0, 0.0, 0.25])
        np.testing.assert_allclose(export.evaluate(artifact, np.zeros((1, 1)))[0], scores / scores.sum(), atol=1e-12)

    def test_zero_missing_type_and_categorical_splits_are_refused(self):
        leaf = {"leaf_index": 0, "leaf_value": 0.0}
        for kwargs in ({"missing": "Zero"}, {"decision": "=="}):
            tree = {"tree_structure": self.node(0, 0, 1.0, leaf, {"leaf_index": 1, "leaf_value": 0.0}, **kwargs)}
            with self.assertRaises(ValueError):
                export.compress_tree(tree, 0)


class Artifact(Fixture):
    def test_groups_partition_the_features(self):
        payload = self.artifact["model"]["payload"]
        self.assertEqual(sorted(payload["features"]), sorted(export.FEATURES))
        self.assertEqual(list(self.artifact["groups"]), ["today", "previous", "variability", "weekday", "sleep",
                                                         "steps", "stress"])

    def test_header_and_reference_rows(self):
        a = self.artifact
        self.assertEqual((a["schema"], a["feature_set"], a["distribution"]),
                         ("risk-model.v2", "sg-v1", {"classes": 20, "low": -10, "high": 9}))
        rows = a["reference"]["rows"]
        self.assertEqual(len(rows), 50)
        self.assertTrue(all(set(r) == set(self.columns) for r in rows))
        again = export.reference_rows(self.train, self.columns, self.settings.seed)
        self.assertEqual(rows, again)                                           # fixed seed
        self.assertNotEqual(rows, export.reference_rows(self.train, self.columns, self.settings.seed + 1))
        self.assertEqual(set(a["feature_params"]), {"spec", "behavior_scales"})
        self.assertEqual(set(a["feature_params"]["behavior_scales"]), {"steps", "sleep_hours", "stress"})
        self.assertTrue(all(v > 0 for v in a["feature_params"]["behavior_scales"].values()))

    def test_reference_rows_hold_nulls_for_missing_values(self):
        frame = pd.DataFrame({"a": [1.0, np.nan, 3.0], "b": [np.nan, 2.0, 3.0]})
        rows = export.reference_rows(frame, ["a", "b"], 0, count=10)
        self.assertEqual(len(rows), 3)
        self.assertIn({"a": None, "b": 2.0}, rows)

    def test_validation_rejects_malformed_files(self):
        def broken(mutate):
            artifact = copy.deepcopy(self.artifact)
            mutate(artifact)
            with self.assertRaises(ValueError):
                export.validate(artifact)
        broken(lambda a: a["groups"]["today"].append("scale"))                   # not disjoint
        broken(lambda a: a["groups"].pop("stress"))                              # does not cover
        broken(lambda a: a["reference"]["rows"][0].pop("dev0"))                  # row without a model feature
        broken(lambda a: a["reference"]["rows"][0].update(extra=1.0))            # row with a non-model feature
        broken(lambda a: a["reference"]["rows"].extend(a["reference"]["rows"]))  # more than 50 rows
        broken(lambda a: a["distribution"].update(classes=19))
        broken(lambda a: next(t for t in a["model"]["payload"]["trees"] if t["split_feature"])["split_feature"]
               .__setitem__(0, 99))
        broken(lambda a: a["model"]["payload"]["trees"].pop())                   # a class lacks a tree
        broken(lambda a: a["model"]["payload"]["trees"][0]["leaf_value"].__setitem__(0, float("nan")))

    def test_booster_with_a_different_feature_count_is_refused(self):
        with self.assertRaises(ValueError):
            export.serialize_booster(self.booster, self.trees, self.columns[:-1], export.GROUPS, [{}], {},
                                     "m", "v", "d")

    def test_only_the_21_sg_features_are_accepted(self):
        with self.assertRaises(ValueError):
            export.build_artifact(self.frame, self.columns[:-1], self.settings, self.garmin, panels.TRAIN_END,
                                  model_id="m", model_version="v", description="d")


class Outputs(Fixture):
    def test_synthetic_file_is_0600_valid_deterministic_and_never_overwritten(self):
        with tempfile.TemporaryDirectory() as tmp:
            first = export.build_synthetic(Path(tmp) / "a" / "model.json")
            second = export.build_synthetic(Path(tmp) / "b.json")
            self.assertEqual(first.stat().st_mode & 0o777, 0o600)
            self.assertEqual(first.read_text(), second.read_text())
            artifact = json.loads(first.read_text())
            export.validate(artifact)
            self.assertLessEqual(len(artifact["model"]["payload"]["trees"]), 12 * bins.N_CLASSES)
            self.assertLess(first.stat().st_size, 400_000)
            with self.assertRaises(FileExistsError):
                export.build_synthetic(first)

    def test_real_run_lifecycle_and_tune_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / ".private"
            tune_dir = root / "runs" / "tune-t"
            tune_dir.mkdir(parents=True, mode=0o700)
            record = {"features": "primary", "selection": {"D1": {**self.config, "n_trees": self.trees}}}
            (tune_dir / "tune.json").write_text(json.dumps(record))
            (tune_dir / "manifest.json").write_text(json.dumps({"status": "complete"}))
            (tune_dir / "run.json").write_text(json.dumps({"settings": asdict(self.settings)}))
            protocol = Path(tmp) / "P.md"
            protocol.write_text(FROZEN)
            splits = panels.SPLITS

            def loader(_, given):
                self.assertEqual(given, splits)
                return study.Loaded(self.frame, {"S": self.columns[:15], "G": self.columns[15:]}, lambda: None), self.garmin
            kwargs = dict(inputs_dir=Path(tmp), root=root, loader=loader, settings=self.settings, check_inputs=False,
                          protocol=protocol, splits=splits)
            path = export.build_real("risk-t", "tune-t", **kwargs)
            self.assertEqual(path, (root / "runs" / "risk-t" / "risk_model_v2.json").resolve())
            run_dir = path.parent
            for item in run_dir.iterdir():
                self.assertEqual(item.stat().st_mode & 0o777, 0o600, item.name)
            self.assertEqual(json.loads((run_dir / "manifest.json").read_text())["status"], "complete")
            started = json.loads((run_dir / "run.json").read_text())
            self.assertEqual(started["tune_run"], "tune-t")
            self.assertIn("rhr_distribution/export.py", started["imported_sources"])   # the code that did the fit
            artifact = json.loads(path.read_text())
            export.validate(artifact)
            self.assertEqual(artifact["model_version"], "risk-t")
            with self.assertRaises(FileExistsError):
                export.build_real("risk-t", "tune-t", **kwargs)
            # a refit that differs from the tune record is refused and recorded as failed
            tampered = {**record, "selection": {"D1": {**record["selection"]["D1"], "n_trees": self.trees + 1}}}
            (tune_dir / "tune.json").write_text(json.dumps(tampered))
            with self.assertRaises(RuntimeError):
                export.build_real("risk-bad", "tune-t", **kwargs)
            failed = json.loads((root / "runs" / "risk-bad" / "manifest.json").read_text())
            self.assertEqual((failed["status"], failed["exception_type"]), ("failed", "RuntimeError"))
            self.assertFalse((root / "runs" / "risk-bad" / "risk_model_v2.json").exists())

    def test_export_with_windows_the_tune_run_did_not_use_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / ".private"
            tune_dir = root / "runs" / "tune-t"
            tune_dir.mkdir(parents=True, mode=0o700)
            (tune_dir / "tune.json").write_text(json.dumps({"features": "primary"}))
            (tune_dir / "manifest.json").write_text(json.dumps({"status": "complete"}))
            (tune_dir / "run.json").write_text(json.dumps({"settings": {"baseline_days": 28}}))   # as before the windows existed
            protocol = Path(tmp) / "P.md"
            protocol.write_text(FROZEN)
            with self.assertRaisesRegex(ValueError, "feature windows"):
                export.build_real("risk-short", "tune-t", root=root, protocol=protocol, check_inputs=False,
                                  settings=replace(self.settings, baseline_days=7, min_baseline_days=1))
            self.assertFalse((root / "runs" / "risk-short").exists())

    def test_real_export_needs_a_frozen_protocol_and_stays_private(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / ".private"
            draft = Path(tmp) / "D.md"
            draft.write_text("# Protocol\n\n> **Status**: **Draft v0.1** — not frozen.\n")
            with self.assertRaises(Exception) as caught:
                export.build_real("risk-t", "tune-t", root=root, protocol=draft, check_inputs=False)
            self.assertEqual(type(caught.exception).__name__, "ProtocolNotFrozen")
            self.assertFalse((root / "runs" / "risk-t").exists())


if __name__ == "__main__":
    unittest.main()
