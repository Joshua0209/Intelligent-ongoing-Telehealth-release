"""gate / tune / evaluate on a synthetic panel: counts-only gate, frozen-protocol guard, lifecycle and disclosure."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import numpy as np
from rhr_common import panels

from rhr_distribution import bins, design, run, study, synthetic

SETTINGS = design.Settings(leaves=(7,), rates=(0.1,), rates_multiclass=(0.1,), min_child=(20,), feature_fraction=(1.0,),
                           max_trees=80, patience=10, n_jobs=1, po_c=(1.0,), folds=5,
                           quantile_levels=(0.1, 0.5, 0.9), windows=(90, 180), shrinkage=(5.0, 20.0),
                           primary_reps=60, secondary_reps=30)
DRAFT = "# Protocol\n\n> **Status**: **Draft v0.1** — not frozen.\n"
FROZEN = "# Protocol\n\n> **Status**: **Frozen v1.0 (test)**.\n"


def synthetic_loaded(seed: int = 0, check=lambda: None) -> study.Loaded:
    frame = synthetic.world(n_persons=40, days=700, seed=seed, start="2022-06-01")
    frame["split"] = panels.assign_split(frame["date"], design.SPLITS)
    frame = frame[frame["split"].notna()].reset_index(drop=True)
    return study.Loaded(frame, {"S": ["dev0", "scale"], "G": ["f1", "f2", "noise"]}, check)


class Gate(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.loaded = synthetic_loaded()
        cls.report = study.diagnostics(cls.loaded, SETTINGS)

    def test_counts_cover_every_split_and_the_retained_sets_follow_the_rules(self):
        for name in design.SPLIT_NAMES:
            entry = self.report["per_split"][name]
            self.assertGreater(entry["rows"], 0)
            self.assertEqual(set(entry["events"]), {"ge3", "ge5", "ge7"})
        test = study.prepare(self.loaded.panel).query("split == 'test'")
        for k in self.report["retained_thresholds"]:
            events = int((test["delta"] >= k).sum())
            self.assertGreaterEqual(events, design.MINIMUM_EVENTS)
            self.assertGreaterEqual(len(test) - events, design.MINIMUM_EVENTS)
        self.assertEqual(self.report["regression_check"], "passed")
        self.assertIn(3, self.report["retained_event_thresholds"])
        self.assertNotIn(7, self.report["retained_event_thresholds"])      # too few synthetic events

    def test_a_failing_regression_check_stops_the_gate(self):
        def broken():
            raise AssertionError("panel differs from Wave 5")
        with self.assertRaises(AssertionError):
            study.diagnostics(synthetic_loaded(check=broken), SETTINGS)

    def test_gate_stops_when_rhr_is_not_on_the_integer_grid(self):
        loaded = synthetic_loaded()
        panel = loaded.panel.copy()
        panel["delta"] = panel["delta"] + 0.3
        with self.assertRaises(ValueError):
            study.diagnostics(study.Loaded(panel, loaded.fams, lambda: None), SETTINGS)

    def test_gate_reports_no_identifiers(self):
        self.assertNotIn("p00", json.dumps(run.clean(self.report)))

    def test_small_splits_are_suppressed(self):
        loaded = synthetic_loaded()
        few = loaded.panel[loaded.panel["participant_id"].isin(["p00", "p01", "p02"])]
        report = study.diagnostics(study.Loaded(few, loaded.fams, lambda: None), SETTINGS)
        self.assertTrue(all(cell == {"suppressed": True} for cell in report["per_split"].values()))


class Lifecycle(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name) / ".private"
        cls.root.mkdir()
        cls.draft = Path(cls.tmp.name) / "DRAFT.md"
        cls.draft.write_text(DRAFT)
        cls.frozen = Path(cls.tmp.name) / "FROZEN.md"
        cls.frozen.write_text(FROZEN)
        cls.loader = lambda _: synthetic_loaded()
        cls.kwargs = dict(root=cls.root, loader=cls.loader, settings=SETTINGS, check_inputs=False, inputs_dir=Path(cls.tmp.name))
        cls.gate = run.execute("gate", "gate-t", protocol=cls.draft, **cls.kwargs)
        cls.tune = run.execute("tune", "tune-t", gate_run="gate-t", protocol=cls.frozen, **cls.kwargs)
        cls.eval = run.execute("evaluate", "eval-t", tune_run="tune-t", protocol=cls.frozen, **cls.kwargs)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def manifest(self, directory: Path) -> dict:
        return json.loads((directory / "manifest.json").read_text())

    def test_every_run_completes_with_provenance(self):
        for directory in (self.gate, self.tune, self.eval):
            self.assertEqual(self.manifest(directory)["status"], "complete")
            start = json.loads((directory / "run.json").read_text())
            self.assertIn("source_sha256", start)
            self.assertIn("protocol_sha256", start)
        self.assertEqual(json.loads((self.eval / "run.json").read_text())["tune_run"], "tune-t")

    def test_tune_and_evaluate_refuse_a_draft_protocol_and_gate_does_not(self):
        with self.assertRaises(run.ProtocolNotFrozen):
            run.execute("tune", "tune-draft", gate_run="gate-t", protocol=self.draft, **self.kwargs)
        self.assertFalse((self.root / "runs" / "tune-draft").exists())

    def test_runs_are_never_overwritten(self):
        with self.assertRaises(FileExistsError):
            run.execute("gate", "gate-t", protocol=self.draft, **self.kwargs)

    def test_outputs_stay_inside_the_private_root_and_are_restricted(self):
        for path in self.eval.iterdir():
            self.assertEqual(path.stat().st_mode & 0o077, 0, path.name)
            self.assertTrue(self.root.resolve() in path.resolve().parents)

    def test_tune_picks_d_best_by_validation_rps_without_test_rows(self):
        record = json.loads((self.tune / "tune.json").read_text())
        candidates = {n: v for n, v in record["validation_rps"].items() if n in design.FORMS}
        self.assertEqual(record["d_best"], min(candidates, key=candidates.get))
        self.assertEqual(record["retained_thresholds"],
                         json.loads((self.gate / "diagnostics.json").read_text())["retained_thresholds"])

    def test_evaluation_report_is_aggregate_and_has_the_primary_family(self):
        text = (self.eval / "evaluation.json").read_text()
        self.assertNotIn("p00", text)
        report = json.loads(text)
        self.assertEqual(report["d_best"], json.loads((self.tune / "tune.json").read_text())["d_best"])
        self.assertIn("rps: D_best vs B2", report["primary"])
        for key, cell in report["primary"].items():
            self.assertIn("p_holm", cell, key)
        self.assertIn("all K=3: D_best vs D0", report["primary"])
        for model in ("B0", "B1", "B2", "D0", *design.FORMS):
            self.assertIn(model, report["models"])
        # a distribution that is correct in form should beat the weaker reference in this world
        self.assertLess(report["primary"]["rps: D_best vs B2"]["delta"], 0.0)
        pit = report["models"][report["d_best"]]["pit"]
        self.assertLess(pit["max_abs_deviation"], 0.06)

    def test_private_arrays_hold_valid_distributions_for_the_test_rows(self):
        arrays = np.load(self.eval / "distributions.npz")
        n = len(arrays["observed_class"])
        for name in ("B0", "B1", "B2", *design.FORMS):
            proba = arrays[f"proba_{name}"].astype(float)
            self.assertEqual(proba.shape, (n, bins.N_CLASSES))
            bins.check_proba(proba, tolerance=1e-4)
        test = study.prepare(synthetic_loaded().panel).query("split == 'test'")
        self.assertEqual(n, len(test))

    def test_evaluate_refuses_when_the_fits_do_not_reproduce_tune(self):
        tampered = json.loads((self.tune / "tune.json").read_text())
        tampered["d_best"] = "B0"
        with self.assertRaises(study.ReproductionError):
            study.evaluate_run(synthetic_loaded(), SETTINGS, tampered)

    def test_a_failed_run_is_recorded_and_not_hidden(self):
        def broken(_):
            raise RuntimeError("secret value 123")
        with self.assertRaises(RuntimeError):
            run.execute("gate", "gate-fail", protocol=self.draft, **{**self.kwargs, "loader": broken})
        manifest = self.manifest(self.root / "runs" / "gate-fail")
        self.assertEqual(manifest["status"], "failed")
        self.assertEqual(manifest["exception_type"], "RuntimeError")
        self.assertNotIn("secret", json.dumps(manifest))


class Features(unittest.TestCase):
    def test_feature_sets_select_the_families_without_duplicates(self):
        fams = {"S": ["a", "b"], "G": ["c"], "Gp": ["d", "a"], "V": ["e"], "C": ["f"], "X": ["g"], "E": ["h"]}
        self.assertEqual(study.columns_of(fams), ["a", "b", "c"])
        self.assertEqual(study.columns_of(fams, "F4"), ["a", "b", "c", "d", "e", "f", "g"])    # no environment, no dupes
        self.assertNotIn("h", study.columns_of(fams, "F4"))

    def test_evaluate_refuses_a_different_feature_set_than_tune(self):
        with self.assertRaises(study.ReproductionError):
            study.evaluate_run(synthetic_loaded(), design.Settings(features="F4"),
                               {"features": "primary", "retained_thresholds": [0], "retained_events": [], "d_best": "D4",
                                "validation_rps": {}})


class Frozen(unittest.TestCase):
    def test_detects_the_frozen_header_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "p.md"
            path.write_text(DRAFT)
            with self.assertRaises(run.ProtocolNotFrozen):
                run.require_frozen(path)
            path.write_text(FROZEN)
            run.require_frozen(path)
            path.write_text("# Protocol\n" + "\n" * 10 + "**Status**: **Frozen**\n")
            with self.assertRaises(run.ProtocolNotFrozen):
                run.require_frozen(path)

    def test_the_real_protocol_header_states_its_status(self):
        header = "\n".join(Path(run.PROTOCOL).read_text().splitlines()[:6])
        self.assertTrue(run.FROZEN.search(header) or "**Draft" in header)


if __name__ == "__main__":
    unittest.main()
