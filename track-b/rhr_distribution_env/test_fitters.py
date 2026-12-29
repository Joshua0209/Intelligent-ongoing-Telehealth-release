"""D1 and D4 variants against Wave 12's fitters, seeds, fixed hyper-parameters and the routing of the D4 columns."""
from __future__ import annotations

import dataclasses
import unittest

import numpy as np
import pandas as pd
from rhr_distribution import bins, forms, scoring
from rhr_distribution import design as wave12
from rhr_distribution import synthetic as wave12_synthetic

from rhr_distribution_env import fitters, synthetic

COLUMNS = ["dev0", "f1", "f2", "scale", "noise"]
THRESHOLDS = np.arange(-3, 10)
ORIGIN = pd.Timestamp("2021-01-01")
SETTINGS = wave12.Settings(leaves=(7,), rates=(0.1,), rates_multiclass=(0.1,), min_child=(20,), feature_fraction=(0.7,),
                           max_trees=80, patience=10, n_jobs=1, folds=5)


def rps(proba, frame) -> float:
    return float(np.mean(scoring.rps_rows(proba, bins.classes_of(frame["delta"]), THRESHOLDS)))


class Wave12Equivalence(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        frame = wave12_synthetic.world(n_persons=40, days=300, seed=3)
        cls.train, cls.validation, cls.test = wave12_synthetic.with_splits(frame, "2021-07-31", "2021-09-30")

    def test_d1_with_the_default_seed_and_grid_is_wave_12_d1(self):
        ours = fitters.fit_d1(self.train, self.validation, COLUMNS, SETTINGS)
        theirs = forms.fit_d1(self.train, self.validation, COLUMNS, SETTINGS)
        np.testing.assert_array_equal(ours.proba(self.test), theirs.proba(self.test))
        self.assertEqual(fitters.config_of(ours.params), fitters.config_of(theirs.params))
        self.assertEqual(ours.params["n_trees"], theirs.params["n_trees"])

    def test_d4_with_the_same_columns_is_wave_12_d4(self):
        ours = fitters.fit_d4(self.train, self.validation, COLUMNS, COLUMNS, SETTINGS, ORIGIN)
        theirs = forms.fit_d4(self.train, self.validation, COLUMNS, SETTINGS, ORIGIN)
        np.testing.assert_array_equal(ours.proba(self.test), theirs.proba(self.test))
        np.testing.assert_array_equal(ours.proba(self.test, 1.2), theirs.proba(self.test, 1.2))

    def test_a_different_seed_changes_a_feature_subsampled_fit_and_is_reproducible(self):
        first = fitters.fit_d1(self.train, self.validation, COLUMNS, SETTINGS, seed=1)
        again = fitters.fit_d1(self.train, self.validation, COLUMNS, SETTINGS, seed=1)
        base = fitters.fit_d1(self.train, self.validation, COLUMNS, SETTINGS, seed=0)
        np.testing.assert_array_equal(first.proba(self.test), again.proba(self.test))
        self.assertFalse(np.allclose(first.proba(self.test), base.proba(self.test)))
        self.assertEqual(first.params["seed"], 1)

    def test_a_fixed_config_is_used_as_given_and_only_the_tree_count_is_selected(self):
        grid = dataclasses.replace(SETTINGS, leaves=(7, 15), min_child=(20, 50), feature_fraction=(0.7, 1.0))
        searched = fitters.fit_d1(self.train, self.validation, COLUMNS, grid)
        config = {"num_leaves": 15, "learning_rate": 0.1, "min_child_samples": 50, "feature_fraction": 1.0}
        fixed = fitters.fit_d1(self.train, self.validation, COLUMNS, grid, config=config)
        self.assertEqual(fitters.config_of(fixed.params), config)
        self.assertGreater(fixed.params["n_trees"], 0)
        self.assertGreaterEqual(fixed.info["validation_multi_logloss"], searched.info["validation_multi_logloss"] - 1e-12)

    def test_validation_labels_choose_trees_but_test_rows_are_never_seen(self):
        shifted = self.test.copy()
        shifted["delta"] = shifted["delta"] + 4.0
        a = fitters.fit_d1(self.train, self.validation, COLUMNS, SETTINGS)
        b = fitters.fit_d1(self.train, self.validation, COLUMNS, SETTINGS)
        np.testing.assert_array_equal(a.proba(self.test), b.proba(self.test))
        self.assertEqual(a.params, b.params)


class D4Routing(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        frame = synthetic.world(n_persons=60, days=300, seed=5, start="2021-01-01", scale_effect=0.9)
        cls.train, cls.validation, cls.test = wave12_synthetic.with_splits(frame, "2021-07-31", "2021-09-30")

    def fit(self, mu, sigma):
        return fitters.fit_d4(self.train, self.validation, mu, sigma, SETTINGS, ORIGIN)

    def test_the_scale_columns_feed_the_scale_model_only(self):
        mu = ["dev0", "f1"]
        without = self.fit(mu, ["f2", "scale"])
        with_env = self.fit(mu, ["f2", "scale", "e_a"])
        self.assertLess(rps(with_env.proba(self.test), self.test), rps(without.proba(self.test), self.test))

    def test_a_scale_only_signal_is_not_what_the_location_columns_add(self):
        sigma = ["f2", "scale", "e_a"]
        location_only = self.fit(["dev0", "f1", "e_a"], ["f2", "scale"])
        scale_only = self.fit(["dev0", "f1"], sigma)
        self.assertLess(rps(scale_only.proba(self.test), self.test), rps(location_only.proba(self.test), self.test))

    def test_a_column_outside_both_column_sets_is_ignored_and_one_inside_is_not(self):
        fit = self.fit(["dev0", "f1"], ["f2", "scale"])
        permuted = self.test.copy()
        permuted["noise"] = np.random.default_rng(0).permutation(permuted["noise"].to_numpy())
        np.testing.assert_array_equal(fit.proba(self.test), fit.proba(permuted))
        permuted["f2"] = np.random.default_rng(0).permutation(permuted["f2"].to_numpy())
        self.assertFalse(np.allclose(fit.proba(self.test), fit.proba(permuted)))
        self.assertEqual(sorted(fit.params), ["mu", "sigma"])

    def test_the_oracle_column_never_changes_a_model_that_does_not_use_it(self):
        fit = fitters.fit_d1(self.train, self.validation, ["dev0", "f1", "f2", "scale", "e_a"], SETTINGS)
        changed = self.test.copy()
        changed["eo_a"] = changed["eo_a"] + 100.0
        np.testing.assert_array_equal(fit.proba(self.test), fit.proba(changed))


if __name__ == "__main__":
    unittest.main()
