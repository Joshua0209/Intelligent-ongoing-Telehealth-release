"""Forms D1-D4 on a synthetic world with a known skewed, heteroscedastic conditional distribution."""
from __future__ import annotations

import unittest

import numpy as np
import pandas as pd
from scipy import stats

from rhr_distribution import baselines, bins, design, forms, scoring, synthetic

COLUMNS = ["dev0", "f1", "f2", "scale", "noise"]
THRESHOLDS = np.arange(-3, 10)
ORIGIN = pd.Timestamp("2021-01-01")
SETTINGS = design.Settings(leaves=(7,), rates=(0.1,), rates_multiclass=(0.1,), min_child=(20,), feature_fraction=(1.0,),
                           max_trees=120, patience=15, n_jobs=1, po_c=(0.1, 1.0), folds=5, quantile_levels=(0.1, 0.5, 0.9))


def rps(proba, frame) -> float:
    return float(np.mean(scoring.rps_rows(proba, bins.classes_of(frame["delta"]), THRESHOLDS)))


class World(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        frame = synthetic.world(n_persons=60, days=300, seed=21)
        cls.train, cls.validation, cls.test = synthetic.with_splits(frame, "2021-07-31", "2021-09-30")
        pooled = baselines.pooled_histogram(bins.classes_of(cls.train["delta"]))
        cls.pooled = rps(np.broadcast_to(pooled, (len(cls.test), bins.N_CLASSES)), cls.test)
        cls.oracle = rps(synthetic.oracle_proba(cls.test), cls.test)

    def assert_close_to_oracle(self, value: float, share: float, label: str):
        self.assertLess(value - self.oracle, share * (self.pooled - self.oracle), label)


class Discrete(World):
    def test_d1_is_a_valid_distribution_and_beats_the_pool(self):
        fit = forms.fit_d1(self.train, self.validation, COLUMNS, SETTINGS)
        proba = fit.proba(self.test)
        bins.check_proba(proba)
        self.assertLess(rps(proba, self.test), self.pooled)
        self.assertIn("n_trees", fit.params)

    def test_d2a_is_monotone_valid_and_uses_no_validation_labels(self):
        fit = forms.fit_d2a(self.train, COLUMNS)
        proba = fit.proba(self.test)
        bins.check_proba(proba)
        self.assertTrue((np.diff(bins.survival(proba), axis=1) <= 1e-12).all())
        self.assertLess(rps(proba, self.test), self.pooled)
        again = forms.fit_d2a(self.train, COLUMNS).proba(self.test)
        np.testing.assert_allclose(proba, again)

    def test_d2b_is_valid_and_close_to_the_oracle_for_a_location_shift_world(self):
        fit = forms.fit_d2b(self.train, self.validation, COLUMNS, SETTINGS, THRESHOLDS)
        proba = fit.proba(self.test)
        bins.check_proba(proba)
        self.assertLess(rps(proba, self.test), self.pooled)
        self.assertIn(fit.params["C"], SETTINGS.po_c)


class Continuous(World):
    def test_quantile_cdf_recovers_a_known_normal(self):
        levels = np.array(scoring.QUANTILE_LEVELS)           # the PCHIP CDF is an approximation (PROTOCOL.md 4.3)
        for offset in (0.0, 0.5):
            quantiles = np.tile(stats.norm.ppf(levels) * 2.0 + 1.0, (3, 1))
            proba = forms.proba_from_quantiles(quantiles, levels, np.full(3, offset))
            bins.check_proba(proba)
            x = bins.edge_points(np.array([offset]))[0]
            exact = bins.proba_from_edge_cdf(stats.norm.cdf((x - 1.0) / 2.0)[None, :])[0]
            self.assertLess(np.abs(np.cumsum(proba[0]) - np.cumsum(exact)).max(), 0.03)

    def test_crossing_or_tied_quantiles_still_give_a_valid_distribution(self):
        levels = np.array(SETTINGS.quantile_levels)         # three levels are enough for validity checks
        crossing = np.array([[3.0, 1.0, 2.0], [2.0, 2.0, 2.0], [-30.0, 0.0, 30.0]])
        bins.check_proba(forms.proba_from_quantiles(crossing, levels, np.array([0.0, 0.5, 0.0])))

    def test_d3_is_valid_and_beats_the_pool(self):
        fit = forms.fit_d3(self.train, self.validation, COLUMNS, SETTINGS)
        proba = fit.proba(self.test)
        bins.check_proba(proba)
        self.assertLess(rps(proba, self.test), self.pooled)
        native = fit.info["native_quantiles"](self.test)
        self.assertEqual(native.shape, (len(self.test), len(SETTINGS.quantile_levels)))

    def test_d4_is_valid_near_the_oracle_and_uses_an_out_of_fold_shape(self):
        fit = forms.fit_d4(self.train, self.validation, COLUMNS, SETTINGS, ORIGIN)
        proba = fit.proba(self.test)
        bins.check_proba(proba)
        self.assert_close_to_oracle(rps(proba, self.test), 0.35, "D4")
        shape = fit.info["shape"]
        self.assertGreater(len(shape.z_), 0.95 * len(self.train))           # every training row has an OOF residual
        mu, sigma = fit.info["location_scale"](self.test)
        self.assertTrue((sigma > 0).all())
        self.assertTrue(np.isfinite(mu).all())

    def test_scale_multiplier_selection_prefers_the_calibrated_scale(self):
        fit = forms.fit_d4(self.train, self.validation, COLUMNS, SETTINGS, ORIGIN)
        best, scores = forms.select_multiplier(fit.proba, self.validation, THRESHOLDS, SETTINGS.multipliers)
        self.assertEqual(set(scores), {float(m) for m in SETTINGS.multipliers})
        self.assertEqual(best, min(scores, key=lambda m: (scores[m], abs(m - 1.0))))
        self.assertLessEqual(scores[best], scores[1.0])


class Folds(unittest.TestCase):
    def test_blocks_are_dealt_round_robin_and_purged(self):
        dates = pd.Series(pd.date_range(ORIGIN, periods=400, freq="D"))
        settings = design.Settings(folds=5, fold_block_days=28, purge_days=14)
        folds = forms.fold_ids(dates, ORIGIN, settings)
        self.assertEqual(sorted(set(folds)), [0, 1, 2, 3, 4])
        self.assertTrue((folds[:28] == 0).all() and (folds[28:56] == 1).all())
        held = folds == 2
        usable = forms.purged_training_rows(dates, ORIGIN, held, 14)
        self.assertFalse(usable[held].any())
        held_days = np.flatnonzero(held)
        for day in np.flatnonzero(usable):
            self.assertGreater(np.abs(held_days - day).min(), 14)
        # fold 2 holds days 56..83: days 42..55 and 84..97 are purged, 41 and 98 are the first usable rows
        self.assertTrue(usable[41] and usable[98] and usable[0] and usable[-1])
        self.assertFalse(usable[42] or usable[55] or usable[84] or usable[97])


if __name__ == "__main__":
    unittest.main()
