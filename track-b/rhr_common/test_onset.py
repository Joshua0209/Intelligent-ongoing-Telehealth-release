"""Onset definitions, metrics, thresholds and the full evaluation on planted and null synthetic worlds."""
from __future__ import annotations

import json
import unittest

import numpy as np
import pandas as pd
from sklearn.metrics import roc_auc_score

from rhr_common import onset as on


class Definitions(unittest.TestCase):
    def test_at_risk_and_onset_follow_the_protocol(self):
        frame = pd.DataFrame({"dev0": [0.0, 2.5, 3.0, 4.0, np.nan, 1.0], "dev1": [0.0, 4.0, 0.0, 0.0, 0.0, np.nan],
                              "delta": [3.0, 3.5, 5.0, 6.0, 4.0, 2.9]})
        risk = on.at_risk(frame, 3)
        self.assertEqual(risk.tolist(), [True, True, False, False, False, True])      # dev0 >= 3 or unknown: not at risk
        onsets = risk & (frame["delta"] >= 3).to_numpy()
        self.assertEqual(onsets.tolist(), [True, True, False, False, False, False])
        strict = on.at_risk(frame, 3, strict=True)
        self.assertEqual(strict.tolist(), [True, False, False, False, False, False])  # yesterday must also be normal/known


class Metrics(unittest.TestCase):
    def test_auroc_matches_sklearn_including_ties(self):
        rng = np.random.default_rng(0)
        y = (rng.random(500) < 0.2).astype(int)
        score = np.round(rng.normal(size=500) + y, 1)
        self.assertAlmostEqual(on.auroc(y, score), roc_auc_score(y, score), places=12)
        self.assertTrue(np.isnan(on.auroc(np.zeros(5), np.arange(5))))

    def test_lift_of_a_perfect_ranking(self):
        y = np.array([1] * 10 + [0] * 90)
        self.assertAlmostEqual(on.lift_top(y, -np.arange(100.0)), 10.0)

    def test_the_alert_threshold_comes_from_validation_negatives_only(self):
        rng = np.random.default_rng(1)
        val_y = np.r_[np.ones(500), np.zeros(9500)].astype(int)
        val_s = np.r_[rng.normal(2, 1, 500), rng.normal(0, 1, 9500)]
        test_y = np.r_[np.ones(600), np.zeros(9400)].astype(int)
        test_s = np.r_[rng.normal(2, 1, 600), rng.normal(0, 1, 9400)]
        a = on.operating_point(val_s, val_y, test_s, test_y, 0.10)
        shifted = on.operating_point(val_s, val_y, test_s + 5.0, test_y, 0.10)      # test scores must not move the threshold
        self.assertGreater(shifted["recall"], a["recall"])
        self.assertAlmostEqual(a["realised_fpr"], 0.10, delta=0.02)
        self.assertAlmostEqual(a["alerts_per_100_days"],
                               100 * (a["recall"] * 600 + a["realised_fpr"] * 9400) / 10000, places=6)
        self.assertAlmostEqual(a["onsets_per_100_days"], 6.0)
        self.assertGreater(a["lift"], 2.5)


    def test_person_and_year_summaries_are_aggregate_and_suppressed_when_small(self):
        rng = np.random.default_rng(3)
        n_people, per = 12, 200
        person = np.repeat([f"x{i}" for i in range(n_people)], per)
        y = (rng.random(n_people * per) < 0.2).astype(int)
        s = rng.normal(size=len(y)) + y
        summary = on.person_auroc(y, s, person)
        self.assertEqual(summary["persons"], n_people)
        self.assertGreater(summary["share_above_chance"], 0.8)
        self.assertNotIn("x0", json.dumps(summary))
        few = on.person_auroc(y[: 5 * per], s[: 5 * per], person[: 5 * per])
        self.assertTrue(few["suppressed"])
        dates = pd.Series(pd.to_datetime("2022-08-01") + pd.to_timedelta(np.arange(len(y)) // n_people, unit="D"))
        years = on.yearly_auroc(y, s, person, dates)
        self.assertTrue(any("auroc" in v or v.get("suppressed") for v in years.values()))






if __name__ == "__main__":
    unittest.main()
