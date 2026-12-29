"""The real panel code (``rhr_inputs_v2``) feeds gate and tune: columns, regression check and leakage (synthetic inputs)."""
from __future__ import annotations

import unittest

import numpy as np
import pandas as pd
from rhr_common.synthetic import cached_inputs

from rhr_distribution import design, study

SPLITS = {"train": ("2020-05-28", "2022-03-30"), "validation": ("2022-04-01", "2022-06-29"),
          "test": ("2022-07-01", "2023-03-01")}
SETTINGS = design.Settings(leaves=(7,), rates=(0.1,), rates_multiclass=(0.1,), min_child=(20,), feature_fraction=(1.0,),
                           max_trees=60, patience=10, n_jobs=1, po_c=(1.0,), quantile_levels=(0.1, 0.5, 0.9),
                           windows=(90,), shrinkage=(20.0,))


class RealPanel(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        raw = cached_inputs(0)
        garmin = raw.garmin_v2.copy()
        garmin["rhr"] = garmin["rhr"].round()                                           # real RHR is an integer
        cls.inputs = raw.with_data(garmin_v2=garmin)
        cls.loaded = study.loaded_from_inputs(cls.inputs, SPLITS)

    def test_panel_has_every_column_the_study_needs(self):
        frame = study.prepare(self.loaded.panel)
        for column in ("participant_id", "date", "split", "delta", "baseline", "dev0", "scale", "cls", "offset", "y3", "y5", "y7"):
            self.assertIn(column, frame.columns)
        for features in design.FEATURE_SETS:
            self.assertTrue(set(study.columns_of(self.loaded.fams, features)) <= set(frame.columns))
        self.assertTrue(np.isfinite(frame["offset"]).all() and set(frame["offset"]) <= {0.0, 0.5})
        self.assertTrue((frame["scale"] >= 1.0).all())

    def test_gate_regression_check_passes_on_the_default_split(self):
        report = study.diagnostics(self.loaded, SETTINGS)
        self.assertEqual(report["regression_check"], "passed")
        self.assertEqual(set(report["per_split"]), set(design.SPLIT_NAMES))

    def test_primary_features_exclude_environment_and_oracle_columns(self):
        columns = study.columns_of(self.loaded.fams)
        self.assertFalse([c for c in columns if c.startswith(("cx_", "px", "e_", "ep", "eo_", "heat"))])
        self.assertTrue(all(c.startswith(("dev", "scale", "wd", "g_")) for c in columns))

    def test_tune_runs_on_the_real_panel_code_without_test_rows(self):
        record = study.tune(self.loaded, SETTINGS, [0, 1, 2], [3])
        self.assertIn(record["d_best"], design.FORMS)
        self.assertEqual(record["features"], "primary")
        for name in ("B0", "B1", "B2", *design.FORMS):
            self.assertTrue(np.isfinite(record["validation_rps"][name]), name)

    def test_changing_test_data_does_not_change_the_selections(self):
        panel = self.loaded.panel.copy()
        test = panel["split"] == "test"
        altered = panel.copy()
        altered.loc[test, "delta"] = altered.loc[test, "delta"] + 5.0
        again = study.Loaded(altered, self.loaded.fams, self.loaded.check_regression)
        first = study.tune(self.loaded, SETTINGS, [0, 1, 2], [3])
        second = study.tune(again, SETTINGS, [0, 1, 2], [3])
        self.assertEqual(first["d_best"], second["d_best"])
        self.assertEqual(first["validation_rps"], second["validation_rps"])
        self.assertEqual(first["selection"]["D4"]["multiplier"], second["selection"]["D4"]["multiplier"])
        self.assertIsInstance(pd.Timestamp(design.SPLITS["test"][0]), pd.Timestamp)


if __name__ == "__main__":
    unittest.main()
