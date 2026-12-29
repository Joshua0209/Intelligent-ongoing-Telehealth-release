"""Classes, discretisation, scores, calibration, baselines and bootstrap of Wave 12 (synthetic worlds only)."""
from __future__ import annotations

import unittest

import numpy as np
import pandas as pd

from rhr_distribution import baselines, bins, design, evaluate, locscale, scoring, synthetic

ORIGIN = pd.Timestamp("2021-01-01")


class Classes(unittest.TestCase):
    def test_class_is_rhr_minus_ceil_baseline(self):
        for baseline in (60.0, 60.5):
            for rhr in range(50, 70):
                delta = rhr - baseline
                self.assertEqual(bins.class_value(bins.classes_of(delta)) , np.clip(rhr - np.ceil(baseline), bins.LOW, bins.HIGH))
                self.assertEqual(int(np.floor(delta)), rhr - int(np.ceil(baseline)))

    def test_clipping_makes_censored_end_classes(self):
        classes = bins.classes_of([-30.0, -9.5, -9.0, 8.5, 9.0, 40.0])
        self.assertEqual(classes.tolist(), [0, 0, 1, 18, 19, 19])
        self.assertEqual(bins.N_CLASSES, 20)

    def test_exceed_is_the_class_sum_and_matches_the_event(self):
        rng = np.random.default_rng(0)
        proba = rng.dirichlet(np.ones(bins.N_CLASSES), size=50)
        for k in bins.EVENT_THRESHOLDS:
            np.testing.assert_allclose(bins.exceed(proba, k), proba[:, k - bins.LOW:].sum(axis=1))
            delta = rng.integers(-12, 14, 200) + rng.integers(0, 2, 200) * 0.5
            self.assertTrue(((delta >= k) == (bins.classes_of(delta) >= k - bins.LOW)).all())
        with self.assertRaises(ValueError):
            bins.exceed(proba, 10)

    def test_survival_and_proba_round_trip(self):
        rng = np.random.default_rng(1)
        proba = rng.dirichlet(np.ones(bins.N_CLASSES), size=30)
        np.testing.assert_allclose(bins.proba_from_survival(bins.survival(proba)), proba, atol=1e-12)
        self.assertEqual(bins.survival(proba).shape, (30, bins.N_CLASSES - 1))

    def test_discretised_continuous_cdf_matches_simulated_integer_rhr(self):
        rng = np.random.default_rng(2)
        for baseline in (62.0, 62.5):
            n = 200_000
            latent = rng.normal(1.3, 2.2, n)
            rhr = np.round(baseline + latent)
            observed = np.bincount(bins.classes_of(rhr - baseline), minlength=bins.N_CLASSES) / n
            from scipy import stats
            x = bins.edge_points(np.array([np.ceil(baseline) - baseline]))
            proba = bins.proba_from_edge_cdf(stats.norm.cdf((x - 1.3) / 2.2))[0]
            np.testing.assert_allclose(proba, observed, atol=0.004)
            self.assertAlmostEqual(proba.sum(), 1.0)
            self.assertAlmostEqual(float(bins.exceed(proba[None, :], 3)[0]), float(np.mean(rhr - baseline >= 3)), delta=0.004)

    def test_probability_checks_and_floor(self):
        proba = np.full((2, bins.N_CLASSES), 1.0 / bins.N_CLASSES)
        bins.check_proba(proba)
        for bad in (proba * 1.1, np.where(np.arange(bins.N_CLASSES) == 0, np.nan, proba), -proba, proba[:, :5]):
            with self.assertRaises(ValueError):
                bins.check_proba(bad)
        floored = bins.apply_floor(np.eye(bins.N_CLASSES)[:2])
        np.testing.assert_allclose(floored.sum(axis=1), 1.0)
        self.assertGreater(floored.min(), 0.0)


class Scores(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.frame = synthetic.world(n_persons=60, days=400, seed=3)
        cls.observed = bins.classes_of(cls.frame["delta"])
        cls.oracle = synthetic.oracle_proba(cls.frame)

    def test_perfect_forecast_scores_zero_and_rps_is_bounded(self):
        observed = np.array([0, 5, 19])
        perfect = np.eye(bins.N_CLASSES)[observed]
        self.assertTrue(np.allclose(scoring.rps_rows(perfect, observed), 0.0))
        worst = np.eye(bins.N_CLASSES)[[19, 0, 0]]
        rows = scoring.rps_rows(worst, observed)
        self.assertTrue(((rows >= 0) & (rows <= 1)).all())
        self.assertAlmostEqual(rows[0], 1.0)

    def test_floor_makes_the_log_score_finite_and_is_shared(self):
        observed = np.array([3])
        wrong = np.eye(bins.N_CLASSES)[[7]]
        expected = -np.log(1e-4 / (1 + bins.N_CLASSES * 1e-4))
        self.assertAlmostEqual(float(scoring.logscore_rows(wrong, observed)[0]), expected)
        self.assertEqual(scoring.floor_active_share(wrong, observed), 1.0)
        self.assertEqual(scoring.floor_active_share(np.eye(bins.N_CLASSES)[[3]], observed), 0.0)

    def test_truth_beats_wrong_forecasts_on_every_proper_score(self):
        overconfident = synthetic.normal_proba(self.frame, 0.4)
        symmetric = synthetic.normal_proba(self.frame, 1.0)
        pooled = np.broadcast_to(baselines.pooled_histogram(self.observed), self.oracle.shape)
        thresholds = np.arange(-3, 10)
        base = np.mean(scoring.rps_rows(self.oracle, self.observed, thresholds))
        for other in (overconfident, symmetric, pooled):
            self.assertLess(base, np.mean(scoring.rps_rows(other, self.observed, thresholds)))
        self.assertLess(scoring.logscore_rows(self.oracle, self.observed).mean(),
                        scoring.logscore_rows(overconfident, self.observed).mean())
        self.assertLess(scoring.pinball_rows(self.oracle, self.observed).mean(),
                        scoring.pinball_rows(pooled, self.observed).mean())

    def test_overconfidence_costs_more_log_score_than_rps(self):
        overconfident = synthetic.normal_proba(self.frame, 0.25)
        thresholds = np.arange(-3, 10)
        rps_ratio = (np.mean(scoring.rps_rows(overconfident, self.observed, thresholds))
                     / np.mean(scoring.rps_rows(self.oracle, self.observed, thresholds)))
        log_ratio = (scoring.logscore_rows(overconfident, self.observed).mean()
                     / scoring.logscore_rows(self.oracle, self.observed).mean())
        self.assertGreater(log_ratio, rps_ratio)

    def test_pit_is_uniform_under_the_truth_and_u_shaped_when_too_narrow(self):
        rng = np.random.default_rng(0)
        good = scoring.pit_values(self.oracle, self.observed, rng)
        histogram = scoring.pit_histogram(good)
        self.assertLess(histogram["max_abs_deviation"], 0.02)
        coverage = scoring.central_coverage(good)
        for level, value in coverage.items():
            self.assertAlmostEqual(value, float(level), delta=0.02)
        narrow = scoring.pit_values(synthetic.normal_proba(self.frame, 0.3), self.observed, rng)
        shares = scoring.pit_histogram(narrow)["share"]
        self.assertGreater(shares[0] + shares[-1], 0.3)
        self.assertLess(scoring.central_coverage(narrow)["0.80"], 0.7)

    def test_spread_terciles_and_conditional_calibration_under_the_truth(self):
        mean, sd = scoring.mean_and_sd(self.oracle)
        cuts = scoring.tercile_cuts(sd)
        groups = scoring.tercile_of(sd, cuts)
        self.assertEqual(set(groups), {0, 1, 2})
        report = scoring.calibration_by_spread(self.oracle, self.observed, self.frame["participant_id"].to_numpy(), cuts,
                                               np.random.default_rng(1))
        for name in ("narrow", "medium", "wide"):
            self.assertAlmostEqual(report[name]["coverage_0.80"], 0.8, delta=0.04)
        self.assertLess(report["narrow"]["mean_predicted_sd"], report["wide"]["mean_predicted_sd"])
        self.assertLess(report["narrow"]["mean_abs_error"], report["wide"]["mean_abs_error"])

    def test_small_cells_are_suppressed(self):
        persons = np.array(["a"] * len(self.observed))
        report = scoring.calibration_by_spread(self.oracle, self.observed, persons, scoring.tercile_cuts(
            scoring.mean_and_sd(self.oracle)[1]), np.random.default_rng(0))
        self.assertTrue(all(cell == {"suppressed": True} for cell in report.values()))

    def test_quantiles_are_ordered(self):
        q = np.column_stack([scoring.quantile_classes(self.oracle, tau) for tau in scoring.QUANTILE_LEVELS])
        self.assertTrue((np.diff(q, axis=1) >= 0).all())
        self.assertTrue((scoring.interval_width(self.oracle, 0.9) >= scoring.interval_width(self.oracle, 0.5)).all())


class Baselines(unittest.TestCase):
    def toy(self):
        dates = pd.to_datetime(["2022-01-01", "2022-01-02", "2022-01-05", "2022-01-06", "2022-01-07"])
        persons = np.array(["a", "a", "a", "a", "b"])
        observed = np.array([4, 5, 6, 7, 9])
        return persons, dates, observed

    def test_counts_use_only_labels_known_at_the_origin(self):
        persons, dates, observed = self.toy()
        counts = baselines.known_label_counts(persons, dates, observed, window=90)
        self.assertEqual(counts[0].sum(), 0)                       # nothing known before the first origin
        self.assertEqual(counts[1, 4], 1)                          # Jan 1's label is known on Jan 2
        self.assertEqual(counts[1].sum(), 1)
        self.assertEqual(counts[3].sum(), 3)                       # Jan 1, 2 and 5 are known on Jan 6
        self.assertEqual(counts[3, 7], 0)                          # the row's own label is not
        self.assertEqual(counts[4].sum(), 0)                       # another person's labels are not used

    def test_window_drops_old_labels(self):
        persons, dates, observed = self.toy()
        counts = baselines.known_label_counts(persons, dates, observed, window=3)
        self.assertEqual(counts[3].sum(), 1)                       # only Jan 5 lies in [Jan 3, Jan 5]

    def test_changing_a_label_never_changes_earlier_rows(self):
        frame = synthetic.world(n_persons=4, days=80, seed=5)
        observed = bins.classes_of(frame["delta"])
        before = baselines.known_label_counts(frame["participant_id"], frame["date"], observed, 90)
        changed = observed.copy()
        row = 40
        changed[row] = (changed[row] + 3) % bins.N_CLASSES
        after = baselines.known_label_counts(frame["participant_id"], frame["date"], changed, 90)
        same_person = (frame["participant_id"] == frame["participant_id"].iloc[row]).to_numpy()
        not_later = ~same_person | (frame["date"] <= frame["date"].iloc[row]).to_numpy()
        np.testing.assert_array_equal(before[not_later], after[not_later])
        self.assertTrue((before[~not_later] != after[~not_later]).any())

    def test_shrinkage_is_a_distribution_and_falls_back_to_the_pool(self):
        pooled = baselines.pooled_histogram(np.array([0, 1, 1, 2, 2, 2]))
        none = baselines.shrunk(np.zeros((2, bins.N_CLASSES)), pooled, 20.0)
        np.testing.assert_allclose(none, np.broadcast_to(pooled, none.shape))
        counts = np.zeros((1, bins.N_CLASSES))
        counts[0, 3] = 100
        mixed = baselines.shrunk(counts, pooled, 20.0)
        self.assertAlmostEqual(mixed.sum(), 1.0)
        self.assertGreater(mixed[0, 3], 0.8)
        with self.assertRaises(ValueError):
            baselines.pooled_histogram(np.array([], dtype=int))


class LocationScale(unittest.TestCase):
    def test_residual_shape_is_a_monotone_cdf_between_zero_and_one(self):
        shape = locscale.ResidualShape(np.random.default_rng(0).normal(size=500))
        x = np.linspace(-6, 6, 200)
        cdf = shape.cdf(x)
        self.assertTrue((np.diff(cdf) >= 0).all())
        self.assertEqual((cdf[0], cdf[-1]), (0.0, 1.0))
        self.assertAlmostEqual(float(shape.cdf(0.0)), 0.5, delta=0.06)

    def test_b2_recovers_the_world_and_approaches_the_oracle(self):
        frame = synthetic.world(n_persons=80, days=400, seed=7)
        train, test = frame.iloc[: len(frame) // 2], frame.iloc[len(frame) // 2:].reset_index(drop=True)
        model = locscale.LinearLocationScale().fit(train["dev0"], train["delta"], train["scale"])
        self.assertAlmostEqual(model.beta_, -0.6, delta=0.05)
        proba = model.predict(test["dev0"], test["scale"], bins.ceil_offset(test["baseline"]))
        bins.check_proba(proba)
        observed = bins.classes_of(test["delta"])
        thresholds = np.arange(-3, 10)
        oracle = np.mean(scoring.rps_rows(synthetic.oracle_proba(test), observed, thresholds))
        got = np.mean(scoring.rps_rows(proba, observed, thresholds))
        pooled = np.mean(scoring.rps_rows(np.broadcast_to(baselines.pooled_histogram(bins.classes_of(train["delta"])),
                                                          proba.shape), observed, thresholds))
        self.assertLess(got - oracle, 0.15 * (pooled - oracle))
        self.assertLess(got, pooled)

    def test_non_positive_scale_is_rejected(self):
        shape = locscale.ResidualShape(np.linspace(-2, 2, 50))
        with self.assertRaises(ValueError):
            locscale.proba_from_location_scale(np.zeros(2), np.array([1.0, 0.0]), np.zeros(2), shape)


class Bootstrap(unittest.TestCase):
    def test_paired_loss_difference_detects_a_real_gap_and_not_a_null(self):
        frame = synthetic.world(n_persons=30, days=300, seed=11)
        observed = bins.classes_of(frame["delta"])
        thresholds = np.arange(-3, 10)
        good = scoring.rps_rows(synthetic.oracle_proba(frame), observed, thresholds)
        bad = scoring.rps_rows(synthetic.normal_proba(frame, 0.3), observed, thresholds)
        boot = evaluate.RowLossBootstrap(frame["date"], ORIGIN)
        counts = boot.counts(300, np.random.default_rng(0))
        gap = boot.compare(good, bad, counts)
        self.assertTrue(gap["favourable"])
        self.assertLess(gap["ci95_date_block"][1], 0.0)
        self.assertLess(gap["p"], 0.05)
        null = boot.compare(good, good, counts)
        self.assertEqual(null["delta"], 0.0)
        self.assertGreater(null["p"], 0.5)

    def test_holm_adjusts_the_family(self):
        family = {"a": {"p": 0.01, "favourable": True}, "b": {"p": 0.04, "favourable": True},
                  "c": {"p": 0.5, "favourable": False}}
        evaluate.add_holm(family)
        self.assertAlmostEqual(family["a"]["p_holm"], 0.03)
        self.assertAlmostEqual(family["b"]["p_holm"], 0.08)
        self.assertTrue(family["a"]["improves"])
        self.assertFalse(family["b"]["improves"])


class Design(unittest.TestCase):
    def test_splits_are_chronological_and_label_safe(self):
        spans = [tuple(pd.Timestamp(v) for v in design.SPLITS[name]) for name in design.SPLIT_NAMES]
        for (_, end), (start, _) in zip(spans, spans[1:], strict=False):
            self.assertGreater((start - end).days, 1)                    # a gap day, so labels never cross a boundary
        self.assertEqual(spans[0][0], pd.Timestamp("2020-05-28"))
        self.assertEqual(design.SPLITS["train"][1], "2022-12-30")
        self.assertEqual(design.SPLITS["test"], ("2023-07-01", "2024-09-16"))

    def test_event_thresholds_are_class_edges(self):
        for k in bins.EVENT_THRESHOLDS:
            self.assertIn(k, bins.EDGES)
        self.assertNotIn(10, bins.EDGES)


if __name__ == "__main__":
    unittest.main()
