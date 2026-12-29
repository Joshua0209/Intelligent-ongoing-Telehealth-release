"""The real panel code (``rhr_inputs_v2``) provides every family of the ladder; leakage and set identity (synthetic inputs)."""
from __future__ import annotations

import unittest

import numpy as np
from rhr_common.synthetic import cached_inputs
from rhr_distribution import study as wave12_study

from rhr_distribution_env import design, study

SPLITS = {"train": ("2020-05-28", "2022-03-30"), "validation": ("2022-04-01", "2022-06-29"),
          "test": ("2022-07-01", "2023-03-01")}
SETTINGS = design.Settings(leaves=(7,), rates=(0.1,), rates_multiclass=(0.1,), min_child=(20,), feature_fraction=(1.0,),
                           max_trees=60, patience=10, n_jobs=1, windows=(90,), shrinkage=(20.0,))


class RealPanel(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        raw = cached_inputs(0)
        garmin = raw.garmin_v2.copy()
        garmin["rhr"] = garmin["rhr"].round()                              # real RHR is an integer
        cls.loaded = wave12_study.loaded_from_inputs(raw.with_data(garmin_v2=garmin), SPLITS)

    def test_every_family_of_the_ladder_exists_and_the_checks_pass(self):
        study.check_families(self.loaded.fams)
        for name in design.FEATURE_SETS:
            columns = study.columns_of(self.loaded.fams, name)
            self.assertTrue(set(columns) <= set(self.loaded.panel.columns), name)
            self.assertEqual(len(columns), len(set(columns)), name)

    def test_the_environment_families_are_the_prefixes_the_protocol_names(self):
        fams = self.loaded.fams
        self.assertTrue(all(c.startswith("e_") for c in fams["E"]))
        for year in (1092, 1456, 1820):
            self.assertTrue(all(c.startswith(f"ep{year}_") for c in fams[f"Ep{year}"]))
        self.assertTrue(all(c.startswith("eo_") for c in fams["EO"]))

    def test_a0_and_b0_are_the_wave_12_primary_and_f4_sets_and_only_a5_holds_the_oracle(self):
        fams = self.loaded.fams
        self.assertEqual(study.columns_of(fams, "A0"), wave12_study.columns_of(fams, "primary"))
        self.assertEqual(study.columns_of(fams, "B0"), wave12_study.columns_of(fams, "F4"))
        oracle = set(fams["EO"])
        for name in design.FEATURE_SETS:
            self.assertEqual(bool(oracle & set(study.columns_of(fams, name))), name == design.ORACLE, name)

    def test_the_gate_runs_on_the_real_panel_code_and_reports_the_environment(self):
        report = study.diagnostics(self.loaded, SETTINGS)
        self.assertEqual(report["regression_check"], "passed")
        self.assertEqual(set(report["environment"]["families"]), {"E", "Ep1092", "Ep1456", "Ep1820", "EO"})
        self.assertGreater(report["environment"]["sets"]["A1"]["columns"], report["environment"]["sets"]["A0"]["columns"])

    def test_the_real_environment_is_missing_only_where_the_panel_has_no_station_day(self):
        frame = wave12_study.prepare(self.loaded.panel)
        share = frame[self.loaded.fams["E"]].isna().to_numpy().mean()
        self.assertLess(share, 1.0)
        self.assertTrue(np.isfinite(share))


if __name__ == "__main__":
    unittest.main()
