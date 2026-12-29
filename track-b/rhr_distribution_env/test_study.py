"""gate / tune / evaluate of Wave 14 on synthetic worlds with a planted environment effect (no ``IOT/``)."""
from __future__ import annotations

import dataclasses
import functools
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np
import pandas as pd
from rhr_common.runs import clean
from rhr_distribution import bins, scoring
from rhr_distribution import study as wave12_study

from rhr_distribution_env import design, fitters, rules, run, study, synthetic

SETTINGS = design.Settings(leaves=(7,), rates=(0.1,), rates_multiclass=(0.1,), min_child=(20,), feature_fraction=(0.7,),
                           max_trees=60, patience=10, n_jobs=1, po_c=(1.0,), folds=5, quantile_levels=(0.1, 0.5, 0.9),
                           windows=(90, 180), shrinkage=(5.0, 20.0), primary_reps=400, secondary_reps=40)
DRAFT = "# Protocol\n\n> **Status**: **Draft v0.1** — not frozen.\n"
FROZEN = "# Protocol\n\n> **Status**: **Frozen v1.0 (test)**.\n"
EFFECTS = {"loc": 0.8, "oracle": 0.8}      # the real environment and the oracle matter, the placebos do not


@functools.cache
def world(seed: int = 0, days: int = 600, **effects) -> study.Loaded:
    return synthetic.loaded(seed=seed, days=days, **effects)


def reference_for(loaded: study.Loaded, settings=SETTINGS) -> dict:
    """What the Wave 12 gate and evaluate runs would hold for this panel: counts, thresholds, test keys and classes."""
    gate = clean(wave12_study.diagnostics(loaded, settings))
    test = wave12_study.split_frames(wave12_study.prepare(loaded.panel))["test"]
    keys = {"participant_id": test["participant_id"].to_numpy(dtype=str),
            "date": pd.to_datetime(test["date"]).dt.strftime("%Y-%m-%d").to_numpy(dtype=str),
            "observed_class": test["cls"].to_numpy()}
    return {"gate": gate, "keys": keys}


class Features(unittest.TestCase):
    def test_the_ladder_adds_exactly_the_families_of_the_protocol_without_duplicates(self):
        fams = {k: list(v) for k, v in synthetic.FAMILIES.items()}
        fams["Gp"] = ["gp_a", "dev0"]                                  # a column shared with S must not repeat
        a0, a1 = study.columns_of(fams, "A0"), study.columns_of(fams, "A1")
        self.assertEqual(a0, ["dev0", "scale", "f1", "f2", "noise"])
        self.assertEqual(a1, [*a0, "e_a", "e_b"])
        self.assertEqual(study.columns_of(fams, "A2"), [*a0, "ep1092_a", "ep1092_b"])
        self.assertEqual(study.columns_of(fams, "B1")[-2:], ["e_a", "e_b"])
        self.assertEqual(len(study.columns_of(fams, "B0")), len(set(study.columns_of(fams, "B0"))))
        for name in design.FEATURE_SETS:
            self.assertEqual(len(study.columns_of(fams, name)), len(set(study.columns_of(fams, name))))

    def test_the_oracle_family_appears_in_the_oracle_set_only(self):
        fams = {k: list(v) for k, v in synthetic.FAMILIES.items()}
        for name in design.FEATURE_SETS:
            self.assertEqual("eo_a" in study.columns_of(fams, name), name == design.ORACLE, name)

    def test_the_f4_base_is_the_wave_12_f4_set_and_a0_its_primary_set(self):
        fams = {k: list(v) for k, v in synthetic.FAMILIES.items()}
        self.assertEqual(study.columns_of(fams, "A0"), wave12_study.columns_of(fams, "primary"))
        self.assertEqual(study.columns_of(fams, "B0"), wave12_study.columns_of(fams, "F4"))

    def test_family_checks_reject_a_leak_an_overlap_and_a_missing_family(self):
        good = {k: list(v) for k, v in synthetic.FAMILIES.items()}
        study.check_families(good)
        leaked = {**good, "S": [*good["S"], "eo_a"]}
        with self.assertRaises(ValueError):
            study.check_families(leaked)
        overlap = {**good, "Ep1092": [*good["Ep1092"], "e_a"]}
        with self.assertRaises(ValueError):
            study.check_families(overlap)
        with self.assertRaises(ValueError):
            study.check_families({k: v for k, v in good.items() if k != "Ep1456"})
        with self.assertRaises(ValueError):
            study.check_families({**good, "E": []})


class Gate(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.loaded = world(**EFFECTS)
        cls.reference = reference_for(cls.loaded)
        cls.report = study.diagnostics(cls.loaded, SETTINGS, cls.reference)

    def test_the_gate_counts_and_reports_environment_missingness_without_fitting(self):
        self.assertEqual(self.report["reference"], {"thresholds_match": True, "counts_match": True,
                                                    "test_keys_and_classes_match": True})
        families = self.report["environment"]["families"]
        self.assertEqual(set(families), {"E", "Ep1092", "Ep1456", "Ep1820", "EO"})
        for group in families.values():
            self.assertEqual(set(group["missing_share"]), set(design.SPLIT_NAMES))
        self.assertEqual(self.report["environment"]["sets"]["A5"]["columns"],
                         self.report["environment"]["sets"]["A1"]["columns"] + 1)
        self.assertIn(3, self.report["retained_event_thresholds"])

    def test_a_missing_share_is_reported_and_a_fully_missing_column_is_counted(self):
        panel = self.loaded.panel.copy()
        panel.loc[panel["split"] == "test", "e_b"] = np.nan
        panel.loc[panel["split"] == "train", "ep1092_a"] = np.nan
        report = study.diagnostics(study.Loaded(panel, self.loaded.fams, lambda: None), SETTINGS)
        self.assertEqual(report["environment"]["families"]["E"]["fully_missing_columns"]["test"], 1)
        self.assertGreater(report["environment"]["families"]["Ep1092"]["missing_share"]["train"], 0.4)

    def test_a_family_that_is_entirely_missing_in_a_split_stops_the_gate(self):
        panel = self.loaded.panel.copy()
        panel.loc[panel["split"] == "validation", self.loaded.fams["E"]] = np.nan
        with self.assertRaises(ValueError):
            study.diagnostics(study.Loaded(panel, self.loaded.fams, lambda: None), SETTINGS)

    def test_a_key_class_count_or_threshold_that_differs_from_wave_12_stops_the_gate(self):
        keys, gate = self.reference["keys"], self.reference["gate"]
        cases = {
            "dropped row": {"gate": gate, "keys": {k: v[1:] for k, v in keys.items()}},
            "shifted date": {"gate": gate, "keys": {**keys, "date": np.concatenate([["2030-01-01"], keys["date"][1:]])}},
            "changed class": {"gate": gate, "keys": {**keys, "observed_class": np.concatenate(
                [[(keys["observed_class"][0] + 1) % bins.N_CLASSES], keys["observed_class"][1:]])}},
            "thresholds": {"gate": {**gate, "retained_thresholds": gate["retained_thresholds"][:-1]}, "keys": keys},
            "counts": {"gate": {**gate, "per_split": {**gate["per_split"], "test": {
                **gate["per_split"]["test"], "rows": gate["per_split"]["test"]["rows"] + 1}}}, "keys": keys},
        }
        for label, reference in cases.items():
            with self.subTest(label), self.assertRaises(study.KeyMismatch):
                study.diagnostics(self.loaded, SETTINGS, reference)

    def test_a_failing_panel_regression_check_stops_the_gate(self):
        def broken():
            raise AssertionError("panel differs from Wave 5")
        with self.assertRaises(AssertionError):
            study.diagnostics(study.Loaded(self.loaded.panel, self.loaded.fams, broken), SETTINGS)

    def test_the_report_names_no_participant(self):
        self.assertNotIn("p00", json.dumps(clean(self.report)))


class Wave12Reproduction(unittest.TestCase):
    def fits(self, **rps):
        return study.Fits(validation_rps={"A0": 0.1, "D4:mu0_sigma0": 0.2, "B0": 0.3, **rps})

    def references(self):
        return {"primary": {"retained_thresholds": [0, 1], "validation_rps": {"D1": 0.1, "D4": 0.2}},
                "f4": {"validation_rps": {"D1": 0.3}}}

    def test_matching_validation_scores_pass_and_report_their_difference(self):
        out = study.check_wave12(self.fits(), [0, 1], self.references())
        self.assertEqual(set(out), {"A0", "D4:mu0_sigma0", "B0"})
        self.assertTrue(all(v <= 1e-9 for v in out.values()))

    def test_any_difference_beyond_the_tolerance_stops_the_run(self):
        for name in ("A0", "D4:mu0_sigma0", "B0"):
            with self.subTest(name), self.assertRaises(study.ReproductionError):
                study.check_wave12(self.fits(**{name: {"A0": 0.1, "D4:mu0_sigma0": 0.2, "B0": 0.3}[name] + 1e-6}),
                                   [0, 1], self.references())

    def test_a_base_model_that_failed_to_fit_or_another_threshold_set_stops_the_run(self):
        with self.assertRaises(study.ReproductionError):
            study.check_wave12(study.Fits(validation_rps={"A0": 0.1, "B0": 0.3}), [0, 1], self.references())
        with self.assertRaises(study.ReproductionError):
            study.check_wave12(self.fits(), [0, 2], self.references())


class Lifecycle(unittest.TestCase):
    """The whole pipeline once: Wave 12 reference runs (written as Terra would have them), then gate, tune and evaluate."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        base = Path(cls.tmp.name)
        cls.root, cls.reference_root = base / ".private", base / "wave12" / ".private"
        for directory in (cls.root, cls.reference_root):
            directory.mkdir(parents=True)
        cls.loaded = world(**EFFECTS)
        cls.reference = reference_for(cls.loaded)
        gate = cls.reference["gate"]
        thresholds, events = gate["retained_thresholds"], gate["retained_event_thresholds"]
        cls.w12_tune = clean(wave12_study.tune(cls.loaded, SETTINGS, thresholds, events))
        cls.w12_tune_f4 = clean(wave12_study.tune(cls.loaded, dataclasses.replace(SETTINGS, features="F4"), thresholds, events))
        cls.write_reference("gate-001", "diagnostics.json", gate)
        cls.write_reference("tune-001", "tune.json", cls.w12_tune)
        cls.write_reference("tune-f4-001", "tune.json", cls.w12_tune_f4)
        cls.write_reference("eval-001", "distributions.npz", cls.reference["keys"])
        cls.draft, cls.frozen = base / "DRAFT.md", base / "FROZEN.md"
        cls.draft.write_text(DRAFT)
        cls.frozen.write_text(FROZEN)
        cls.kwargs = dict(root=cls.root, reference_root=cls.reference_root, loader=lambda _: cls.loaded, settings=SETTINGS,
                          check_inputs=False, inputs_dir=base)
        cls.refs = dict(ref_gate="gate-001", ref_eval="eval-001")
        cls.gate = run.execute("gate", "gate-t", protocol=cls.draft, **cls.refs, **cls.kwargs)
        cls.tune = run.execute("tune", "tune-t", protocol=cls.frozen, gate_run="gate-t", ref_tune="tune-001",
                               ref_tune_f4="tune-f4-001", **cls.kwargs)
        cls.eval = run.execute("evaluate", "eval-t", protocol=cls.frozen, tune_run="tune-t", **cls.kwargs)
        cls.report = json.loads((cls.eval / "evaluation.json").read_text())
        cls.tune_record = json.loads((cls.tune / "tune.json").read_text())

    @classmethod
    def write_reference(cls, run_id, name, content):
        directory = cls.reference_root / "runs" / run_id
        directory.mkdir(parents=True)
        (directory / "manifest.json").write_text(json.dumps({"status": "complete"}))
        if name.endswith(".npz"):
            np.savez(directory / name, **content)
        else:
            (directory / name).write_text(json.dumps(content))

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def manifest(self, directory: Path) -> dict:
        return json.loads((directory / "manifest.json").read_text())

    # ---- lifecycle and provenance
    def test_every_run_completes_with_provenance_and_the_references_it_read(self):
        for directory in (self.gate, self.tune, self.eval):
            self.assertEqual(self.manifest(directory)["status"], "complete")
            start = json.loads((directory / "run.json").read_text())
            self.assertIn("source_sha256", start)
            self.assertIn("protocol_sha256", start)
        start = json.loads((self.tune / "run.json").read_text())
        self.assertEqual({"diagnostics.json", "wave12_tune.json", "wave12_tune_f4.json"}, set(start["reference_sha256"]))
        self.assertIn("rhr_distribution/forms.py", start["imported_sources"])

    def test_tune_and_evaluate_refuse_a_draft_protocol_and_gate_does_not(self):
        with self.assertRaises(run.ProtocolNotFrozen):
            run.execute("tune", "tune-draft", protocol=self.draft, gate_run="gate-t", ref_tune="tune-001",
                        ref_tune_f4="tune-f4-001", **self.kwargs)
        with self.assertRaises(run.ProtocolNotFrozen):
            run.execute("evaluate", "eval-draft", protocol=self.draft, tune_run="tune-t", **self.kwargs)
        self.assertFalse((self.root / "runs" / "tune-draft").exists())

    def test_runs_are_never_overwritten_and_a_command_needs_its_references(self):
        with self.assertRaises(FileExistsError):
            run.execute("gate", "gate-t", protocol=self.draft, **self.refs, **self.kwargs)
        with self.assertRaises(ValueError):
            run.execute("tune", "tune-x", protocol=self.frozen, gate_run="gate-t", **self.kwargs)

    def test_a_failed_run_is_recorded_without_the_message(self):
        def broken(_):
            raise RuntimeError("secret value 123")
        with self.assertRaises(RuntimeError):
            run.execute("gate", "gate-fail", protocol=self.draft, **self.refs, **{**self.kwargs, "loader": broken})
        manifest = self.manifest(self.root / "runs" / "gate-fail")
        self.assertEqual((manifest["status"], manifest["exception_type"]), ("failed", "RuntimeError"))
        self.assertNotIn("secret", json.dumps(manifest))

    def test_outputs_stay_inside_the_private_root_and_are_restricted(self):
        for path in self.eval.iterdir():
            self.assertEqual(path.stat().st_mode & 0o077, 0, path.name)
            self.assertIn(self.root.resolve(), path.resolve().parents)

    # ---- tune
    def test_tune_reproduces_wave_12_and_reads_only_train_and_validation(self):
        differences = self.tune_record["wave12_reproduction_abs_difference"]
        self.assertEqual(set(differences), {"A0", "D4:mu0_sigma0", "B0"})
        self.assertTrue(all(v <= 1e-9 for v in differences.values()))
        self.assertEqual(self.tune_record["retained_thresholds"], self.reference["gate"]["retained_thresholds"])
        for name in (*design.D1_SETS, "D4:mu1_sigma1", "A1#s4", "A1~fixed", "A2~fixed"):
            self.assertTrue(np.isfinite(self.tune_record["validation_rps"][name]), name)
        self.assertEqual(self.tune_record["failures"], {})

    def test_fixed_hyper_parameters_are_those_selected_for_the_base(self):
        selection = self.tune_record["selection"]
        for name in design.FIXED_HP_SETS:
            for key in fitters.CONFIG_KEYS:
                self.assertEqual(selection[design.fixed_hp_name(name)][key], selection["A0"][key])

    def test_a_tune_that_does_not_match_wave_12_leaves_a_failed_run(self):
        broken = {**self.w12_tune, "validation_rps": {**self.w12_tune["validation_rps"], "D1": 0.5}}
        self.write_reference("tune-bad", "tune.json", broken)
        with self.assertRaises(study.ReproductionError):
            run.execute("tune", "tune-bad-run", protocol=self.frozen, gate_run="gate-t", ref_tune="tune-bad",
                        ref_tune_f4="tune-f4-001", **self.kwargs)
        manifest = self.manifest(self.root / "runs" / "tune-bad-run")
        self.assertEqual((manifest["status"], manifest["exception_type"]), ("failed", "ReproductionError"))

    # ---- evaluate: the pre-registered family and rules
    def test_the_primary_family_is_holm_adjusted_and_found_the_planted_effect(self):
        primary = self.report["primary"]
        family = primary["family"]
        self.assertEqual(primary["holm_size"], len(family))
        self.assertIn("rps: A1 vs A0", family)
        self.assertTrue(any(key.startswith("onset K=3") for key in family))
        for key, cell in family.items():
            self.assertIn("p_holm", cell, key)
        self.assertLess(family["rps: A1 vs A0"]["delta"], 0.0)
        self.assertTrue(family["rps: A1 vs A0"]["improves"])
        self.assertEqual(primary["verdicts"]["rps"], "helps")
        self.assertEqual(primary["overall_rps"], "detected_gain")
        self.assertFalse(primary["effect_size"]["excludes_practical_gain"])

    def test_placebos_do_not_help_and_the_real_environment_beats_them(self):
        for placebo in design.PLACEBOS:
            self.assertLess(self.report["descriptive"][f"rps: A1 vs {placebo}"]["delta"], 0.0, placebo)
            self.assertGreater(self.report["models"][placebo]["test_rps"], self.report["models"]["A1"]["test_rps"])

    def test_the_oracle_gains_more_than_the_real_environment(self):
        self.assertLess(self.report["descriptive"]["rps: A5 vs A1"]["delta"], 0.0)
        self.assertLess(self.report["descriptive"]["rps: A5 vs A0"]["delta"], self.report["primary"]["family"]["rps: A1 vs A0"]["delta"])

    def test_the_d4_variants_put_a_location_effect_in_the_location_model(self):
        mu, sigma = (self.report["descriptive"][f"rps: D4:{v} vs D4:mu0_sigma0"]["delta"] for v in ("mu1_sigma0", "mu0_sigma1"))
        self.assertLess(mu, 0.0)
        self.assertLess(mu, sigma)

    def test_per_threshold_briers_cover_the_retained_set_and_the_effect_is_in_the_body_of_the_distribution(self):
        for k in self.report["retained_thresholds"]:
            self.assertIn(f"brier K'={k}: A1 vs A0", self.report["descriptive"])
        mean = np.mean([self.report["descriptive"][f"brier K'={k}: A1 vs A0"]["delta"] for k in self.report["retained_thresholds"]])
        self.assertAlmostEqual(mean, self.report["primary"]["family"]["rps: A1 vs A0"]["delta"], places=9)

    def test_the_seed_floor_and_the_season_strata_are_reported(self):
        floors = self.report["primary"]["seed_floor"]
        self.assertEqual(set(floors), {"A0", "A1"})
        self.assertEqual(floors["A0"]["seeds"], list(design.SEEDS))
        self.assertGreaterEqual(floors["A0"]["range"], 0.0)
        self.assertIsInstance(self.report["primary"]["rps_within_seed_noise"], bool)
        for key in ("season: months 6-9", "season: other months"):
            cell = self.report["descriptive"][key]
            self.assertTrue(cell.get("suppressed") or "delta" in cell)

    def test_event_level_cells_follow_wave_8_for_the_direct_and_the_summed_scores(self):
        d = self.report["descriptive"]
        for k in self.report["retained_events"]:
            self.assertIn(f"all K={k}: D1 A1 vs A0", d)
            self.assertIn(f"all K={k}: D0 A1 vs A0", d)
        self.assertIn("onset K=3: D0 A1 vs A2", d)
        self.assertIn("onset K=3: D1 A1 vs A4", d)

    def test_report_is_aggregate_and_names_no_participant(self):
        text = (self.eval / "evaluation.json").read_text()
        self.assertNotIn("p00", text)
        self.assertEqual(self.report["failures"], {})

    def test_private_arrays_hold_valid_distributions_for_the_test_rows(self):
        arrays = np.load(self.eval / "distributions.npz")
        test = wave12_study.split_frames(wave12_study.prepare(self.loaded.panel))["test"]
        self.assertEqual(len(arrays["observed_class"]), len(test))
        np.testing.assert_array_equal(arrays["observed_class"], test["cls"].to_numpy())
        for name in design.D1_SETS:
            proba = arrays[f"proba_{name}"].astype(float)
            self.assertEqual(proba.shape, (len(test), bins.N_CLASSES))
            bins.check_proba(proba, tolerance=1e-4)

    def test_the_base_distribution_on_test_is_what_the_fitted_d1_predicts(self):
        arrays = np.load(self.eval / "distributions.npz")
        losses = scoring.rps_rows(arrays["proba_A0"].astype(float), arrays["observed_class"], self.report["retained_thresholds"])
        self.assertAlmostEqual(float(losses.mean()), self.report["models"]["A0"]["test_rps"], places=5)

    def test_evaluate_stops_when_the_refits_do_not_reproduce_tune(self):
        tampered = json.loads(json.dumps(self.tune_record))
        tampered["validation_rps"]["A1"] += 1e-6
        with self.assertRaises(study.ReproductionError):
            study.evaluate_run(self.loaded, SETTINGS, tampered)
        missing = json.loads(json.dumps(self.tune_record))
        missing["validation_rps"]["A9"] = 0.1
        with mock.patch.object(study, "fit_models", return_value=study.Fits(validation_rps={})):
            with self.assertRaises(study.ReproductionError):
                study.evaluate_run(self.loaded, SETTINGS, missing)


class Leakage(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.settings = dataclasses.replace(SETTINGS, max_trees=40)
        cls.loaded = world(seed=3, days=420, **EFFECTS)

    def tune(self, loaded):
        with mock.patch.object(study, "check_wave12", return_value={}):
            return study.tune(loaded, self.settings, [0, 1, 2, 3], [3], references={})

    def test_changing_test_rows_does_not_change_any_selection_or_validation_score(self):
        panel = self.loaded.panel.copy()
        test = panel["split"] == "test"
        altered = panel.copy()
        altered.loc[test, "delta"] = altered.loc[test, "delta"] + 5.0
        altered.loc[test, self.loaded.fams["E"] + self.loaded.fams["EO"]] += 3.0
        first = self.tune(self.loaded)
        second = self.tune(study.Loaded(altered, self.loaded.fams, self.loaded.check_regression))
        self.assertEqual(first["validation_rps"], second["validation_rps"])
        self.assertEqual(first["selection"], second["selection"])

    def test_the_oracle_columns_do_not_change_a_non_oracle_model(self):
        panel = self.loaded.panel.copy()
        panel[self.loaded.fams["EO"]] = panel[self.loaded.fams["EO"]] * -7.0 + 11.0
        first = self.tune(self.loaded)
        second = self.tune(study.Loaded(panel, self.loaded.fams, self.loaded.check_regression))
        for name in design.D1_SETS:
            if name != design.ORACLE:
                self.assertEqual(first["validation_rps"][name], second["validation_rps"][name], name)
        self.assertNotEqual(first["validation_rps"][design.ORACLE], second["validation_rps"][design.ORACLE])


class NullWorld(unittest.TestCase):
    """With a pure-noise environment the primary rule must not report a gain and the effect-size rule must stay honest."""

    def test_no_environment_signal_means_no_detected_gain(self):
        loaded = world(seed=8, days=600)
        frame = wave12_study.prepare(loaded.panel)
        parts = wave12_study.split_frames(frame)
        origin = pd.Timestamp(design.SPLITS["train"][0])
        thresholds = list(range(-3, 8))
        small = dataclasses.replace(SETTINGS, feature_fraction=(1.0,))
        a0 = fitters.fit_d1(parts["train"], parts["validation"], study.columns_of(loaded.fams, "A0"), small)
        a1 = fitters.fit_d1(parts["train"], parts["validation"], study.columns_of(loaded.fams, "A1"), small)
        test = parts["test"]
        observed = test["cls"].to_numpy()
        loss0 = scoring.rps_rows(a0.proba(test), observed, thresholds)
        loss1 = scoring.rps_rows(a1.proba(test), observed, thresholds)
        from rhr_distribution import evaluate
        bootstrap = evaluate.RowLossBootstrap(test["date"], origin)
        counts = bootstrap.counts(200, np.random.default_rng(0))
        cell = evaluate.add_holm({"rps": bootstrap.compare(loss1, loss0, counts)})["rps"]
        effect = rules.effect_size(bootstrap, loss1, loss0, counts)
        verdict = rules.verdict(cell, [0.001, 0.001, 0.001], higher_is_better=False)
        self.assertIn(verdict, ("not_detected", "worse"))
        self.assertNotEqual(rules.overall(verdict, effect), "detected_gain")
        self.assertGreater(effect["ci95_relative"][1], effect["ci95_relative"][0])
        self.assertEqual(effect["excludes_practical_gain"], effect["ci95_relative"][0] > -design.RELEVANT_RELATIVE_GAIN)


if __name__ == "__main__":
    unittest.main()
