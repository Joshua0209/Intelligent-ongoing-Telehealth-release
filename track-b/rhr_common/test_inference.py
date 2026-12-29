"""Bootstrap and metric correctness (no restricted data)."""
from __future__ import annotations

import unittest

import numpy as np
import pandas as pd

from rhr_common import inference
from rhr_common import onset as on


class WeightedAuroc(unittest.TestCase):
    def test_equals_auroc_of_the_expanded_resample_including_ties(self):
        rng = np.random.default_rng(0)
        y = (rng.random(300) < 0.25).astype(int)
        score = np.round(rng.normal(size=300) + y, 1)
        weights = rng.integers(0, 4, size=(5, 300)).astype(float)
        draws = inference.WeightedAuroc(y, score).draws(weights)
        for row, value in zip(weights, draws):
            index = np.repeat(np.arange(300), row.astype(int))
            self.assertAlmostEqual(value, on.auroc(y[index], score[index]), places=12)

    def test_degenerate_resample_is_nan(self):
        y = np.array([0, 0, 1, 1])
        draws = inference.WeightedAuroc(y, np.arange(4.0)).draws(np.array([[1.0, 1.0, 0.0, 0.0]]))
        self.assertTrue(np.isnan(draws[0]))


class Evaluator(unittest.TestCase):
    def setUp(self):
        rng = np.random.default_rng(1)
        n = 3000
        self.dates = pd.Timestamp("2022-07-01") + pd.to_timedelta(rng.integers(0, 600, n), unit="D")
        self.y = (rng.random(n) < 0.2).astype(int)
        self.signal = np.clip(0.15 + 0.2 * self.y + rng.normal(0, 0.1, n), 0.01, 0.99)
        self.noise = np.clip(0.2 + rng.normal(0, 0.1, n), 0.01, 0.99)
        self.origin = pd.Timestamp("2020-05-28")

    def test_brier_draws_match_direct_computation(self):
        evaluator = inference.Evaluator("all", self.y, self.dates, self.origin)
        counts = evaluator.counts(4, np.random.default_rng(0))
        draws = evaluator.draws(self.signal, counts)
        for row, value in zip(counts, draws):
            index = np.repeat(np.arange(len(self.y)), row[evaluator.block].astype(int))
            self.assertAlmostEqual(value, float(np.mean((self.signal[index] - self.y[index]) ** 2)), places=12)

    def test_signal_beats_noise_and_noise_does_not_beat_itself(self):
        for task in ("onset", "all"):
            evaluator = inference.Evaluator(task, self.y, self.dates, self.origin)
            counts = evaluator.counts(400, np.random.default_rng(3))
            win = evaluator.compare(self.signal, self.noise, counts, ("s", "n"))
            self.assertTrue(win["favourable"])
            self.assertLess(win["p"], 0.02)
            same = evaluator.compare(self.noise, self.noise, counts, ("n", "n"))
            self.assertEqual(same["delta"], 0.0)
            self.assertGreater(same["p"], 0.5)

    def test_cache_does_not_mix_resample_sets(self):
        evaluator = inference.Evaluator("all", self.y, self.dates, self.origin)
        a = evaluator.counts(20, np.random.default_rng(0))
        b = evaluator.counts(30, np.random.default_rng(1))
        self.assertEqual(len(evaluator.draws(self.signal, a, "m")), 20)
        self.assertEqual(len(evaluator.draws(self.signal, b, "m")), 30)

    def test_small_relative_brier_change_is_flagged(self):
        evaluator = inference.Evaluator("all", self.y, self.dates, self.origin)
        counts = evaluator.counts(50, np.random.default_rng(0))
        tweak = np.clip(self.signal + 1e-4, 0.01, 0.99)
        self.assertTrue(evaluator.compare(tweak, self.signal, counts)["small_effect"])
        self.assertFalse(evaluator.compare(self.noise, self.signal, counts)["small_effect"])


class Holm(unittest.TestCase):
    def test_step_down_adjustment(self):
        self.assertEqual(inference.holm([0.01, 0.04, 0.03]), [0.03, 0.06, 0.06])
        family = inference.add_holm({"a": {"p": 0.001, "favourable": True}, "b": {"p": 0.2, "favourable": True},
                                "c": {"p": 0.001, "favourable": False}})
        self.assertTrue(family["a"]["improves"])
        self.assertFalse(family["b"]["improves"])
        self.assertTrue(family["c"]["significant"] and not family["c"]["improves"])


class Summaries(unittest.TestCase):
    def test_calibration_of_a_calibrated_forecast_and_skill(self):
        rng = np.random.default_rng(0)
        p = rng.uniform(0.02, 0.6, 40000)
        y = (rng.random(40000) < p).astype(int)
        cal = inference.calibration(y, p)
        self.assertAlmostEqual(cal["slope"], 1.0, delta=0.08)
        self.assertAlmostEqual(cal["intercept"], 0.0, delta=0.08)
        persons = np.arange(40000) % 25
        dates = pd.Timestamp("2022-07-01") + pd.to_timedelta(np.arange(40000) % 700, unit="D")
        out = inference.summary("all", y, p, persons, dates, float(y.mean()))
        self.assertGreater(out["brier_skill"], 0.0)
        self.assertNotIn("per_person", out)
        self.assertIn("per_person", inference.summary("all", y, p, persons, dates, float(y.mean()), detail=True))

    def test_summary_withholds_small_groups(self):
        y = np.r_[np.ones(40), np.zeros(200)].astype(int)
        score = np.linspace(0, 1, 240)
        persons = np.arange(240) % 4                                    # 4 people only
        dates = pd.Timestamp("2022-07-01") + pd.to_timedelta(np.arange(240), unit="D")
        out = inference.summary("onset", y, score, persons, dates, 0.1, detail=True)
        self.assertTrue(out["per_person"]["suppressed"])
        self.assertTrue(all(v.get("suppressed") for v in out["per_year"].values()))


if __name__ == "__main__":
    unittest.main()
