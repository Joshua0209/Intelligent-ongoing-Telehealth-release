"""The reading rules (PROTOCOL.md section 5) on constructed bootstrap results."""
from __future__ import annotations

import unittest

import numpy as np
import pandas as pd
from rhr_distribution import evaluate

from rhr_distribution_env import design, rules

ORIGIN = pd.Timestamp("2023-07-01")


def cell(significant=True, favourable=True, delta=-0.001):
    return {"significant": significant, "favourable": favourable, "delta": delta}


class Verdict(unittest.TestCase):
    def test_a_significant_gain_over_every_placebo_is_attributed_to_the_environment(self):
        self.assertEqual(rules.verdict(cell(), [-0.0005, -0.0002, -0.0001], higher_is_better=False), "helps")
        self.assertEqual(rules.verdict(cell(delta=0.01), [0.02, 0.01, 0.005], higher_is_better=True), "helps")

    def test_a_gain_that_one_placebo_matches_is_not_attributed(self):
        self.assertEqual(rules.verdict(cell(), [-0.0005, 0.0001, -0.0001], higher_is_better=False),
                         "not_attributed_to_environment")
        self.assertEqual(rules.verdict(cell(), [0.0, -0.0005, -0.0001], higher_is_better=False),
                         "not_attributed_to_environment")        # a tie is not better
        self.assertEqual(rules.verdict(cell(), [0.02, -0.01, 0.01], higher_is_better=True),
                         "not_attributed_to_environment")

    def test_missing_placebos_prevent_attribution(self):
        self.assertEqual(rules.verdict(cell(), [-0.0005], higher_is_better=False), "placebo_missing")

    def test_significance_and_direction(self):
        self.assertEqual(rules.verdict(cell(significant=False), [-1, -1, -1], False), "not_detected")
        self.assertEqual(rules.verdict(cell(favourable=False, delta=0.001), [-1, -1, -1], False), "worse")

    def test_overall_label_combines_the_verdict_with_the_effect_size(self):
        excluded, open_ = {"excludes_practical_gain": True}, {"excludes_practical_gain": False}
        self.assertEqual(rules.overall("helps", open_), "detected_gain")
        self.assertEqual(rules.overall("not_attributed_to_environment", excluded), "gain_not_attributed_to_environment")
        self.assertEqual(rules.overall("worse", excluded), "worse")
        self.assertEqual(rules.overall("not_detected", excluded), "no_practical_gain")
        self.assertEqual(rules.overall("not_detected", open_), "inconclusive")


def losses(effect: float, noise: float, blocks: int, seed: int = 0):
    rng = np.random.default_rng(seed)
    days = blocks * 28
    dates = np.repeat(pd.date_range(ORIGIN, periods=days, freq="D"), 20)
    base = 0.10 + rng.normal(0.0, 0.02, len(dates))
    env = base * (1.0 + effect) + rng.normal(0.0, noise, len(dates))
    return dates, base, env


class EffectSize(unittest.TestCase):
    def run_rule(self, effect, noise, blocks):
        dates, base, env = losses(effect, noise, blocks)
        bootstrap = evaluate.RowLossBootstrap(dates, ORIGIN)
        counts = bootstrap.counts(400, np.random.default_rng(1))
        return rules.effect_size(bootstrap, env, base, counts)

    def test_no_effect_in_a_large_sample_excludes_a_one_percent_gain(self):
        result = self.run_rule(0.0, 0.002, blocks=24)
        self.assertTrue(result["excludes_practical_gain"])
        self.assertAlmostEqual(result["relative"], 0.0, delta=0.003)
        self.assertLess(result["ci95_relative"][0], 0.0)

    def test_a_two_percent_gain_is_not_excluded(self):
        result = self.run_rule(-0.02, 0.002, blocks=24)
        self.assertFalse(result["excludes_practical_gain"])
        self.assertAlmostEqual(result["relative"], -0.02, delta=0.003)

    def test_a_noisy_small_sample_cannot_exclude_the_gain_and_reports_a_wide_mde(self):
        small = self.run_rule(0.0, 0.05, blocks=4)
        large = self.run_rule(0.0, 0.002, blocks=24)
        self.assertFalse(small["excludes_practical_gain"])
        self.assertGreater(small["mde_relative"], design.RELEVANT_RELATIVE_GAIN)
        self.assertGreater(small["mde_relative"], 5 * large["mde_relative"])
        self.assertAlmostEqual(small["mde_relative"], design.MDE_FACTOR * small["se_relative"])

    def test_the_margin_is_a_parameter_of_the_rule_not_of_the_data(self):
        dates, base, env = losses(-0.02, 0.002, 24)
        bootstrap = evaluate.RowLossBootstrap(dates, ORIGIN)
        counts = bootstrap.counts(400, np.random.default_rng(1))
        self.assertTrue(rules.effect_size(bootstrap, env, base, counts, delta=0.05)["excludes_practical_gain"])
        self.assertFalse(rules.effect_size(bootstrap, env, base, counts, delta=0.01)["excludes_practical_gain"])


class SeedFloor(unittest.TestCase):
    def test_range_and_the_within_noise_flag(self):
        floor = rules.seed_floor({0: 0.1000, 1: 0.1004, 2: 0.0998, 3: 0.1001, 4: 0.1003})
        self.assertAlmostEqual(floor["range"], 0.0006)
        self.assertEqual(floor["seeds"], [0, 1, 2, 3, 4])
        self.assertTrue(rules.within_seed_noise(-0.0004, floor))
        self.assertFalse(rules.within_seed_noise(-0.001, floor))


if __name__ == "__main__":
    unittest.main()
