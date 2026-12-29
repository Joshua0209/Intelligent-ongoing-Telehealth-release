"""Wave 3 forecasting pipeline on synthetic worlds (no restricted data)."""
from __future__ import annotations

import unittest

import numpy as np
import pandas as pd

from rhr_common import panels


def constant_person(values, start="2021-01-01"):
    dates = pd.date_range(start, periods=len(values))
    return pd.DataFrame({"participant_id": "p", "date": dates, "rhr": values, "steps": 5000.0})


class Labels(unittest.TestCase):
    def test_exactly_three_and_five_are_events_and_tomorrow_never_enters_the_baseline(self):
        values = [60.0] * 40 + [63.0, 65.0, 60.0]
        frame = panels.rhr_panel(constant_person(values)).set_index("date")
        origin = pd.Timestamp("2021-01-01") + pd.Timedelta(days=39)
        row = frame.loc[origin]
        self.assertEqual(row["baseline"], 60.0)
        self.assertEqual((row["y3"], row["y5"]), (1.0, 0.0))               # +3 counts, +5 does not
        next_row = frame.loc[origin + pd.Timedelta(days=1)]
        self.assertEqual((next_row["y3"], next_row["y5"]), (1.0, 1.0))
        changed = panels.rhr_panel(constant_person(values[:40] + [99.0, 65.0, 60.0])).set_index("date").loc[origin]
        self.assertEqual(changed["baseline"], 60.0)                         # RHR(t+1) changes y, not b_t
        self.assertNotEqual(changed["delta"], row["delta"])

    def test_non_worn_days_are_unknown_not_normal(self):
        data = constant_person([60.0] * 45)
        data.loc[41, "steps"] = 0.0
        frame = panels.rhr_panel(data).set_index("date")
        self.assertTrue(np.isnan(frame.loc[pd.Timestamp("2021-01-01") + pd.Timedelta(days=40), "y3"]))
















if __name__ == "__main__":
    unittest.main()
