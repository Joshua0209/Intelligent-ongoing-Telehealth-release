"""Climatology, anomalies and window exposures (synthetic)."""
from __future__ import annotations

import unittest

import numpy as np
import pandas as pd

from rhr_common import air
from rhr_common.synthetic import make_air


class Climatology(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.air = make_air(n_stations=2)
        cls.series = air.station_series(cls.air)
        cls.clim = air.climatology(cls.series)

    def test_only_base_years_enter_the_climatology(self):
        changed = self.air.copy()
        changed.loc[changed["date"] >= "2020-01-01", list(air.CHANNELS)] += 1e4
        again = air.climatology(air.station_series(changed))
        for key, value in self.clim.items():
            np.testing.assert_array_equal(again[key], value)
        changed = self.air.copy()
        changed.loc[changed["date"].dt.year == 2016, "co"] += 5.0
        self.assertFalse(np.allclose(air.climatology(air.station_series(changed))[("S0", "co")],
                                     self.clim[("S0", "co")], equal_nan=True))

    def test_seasonal_signal_is_removed_but_departures_remain(self):
        frames, scales = air.anomalies(self.series, self.clim)
        values = frames["S0"].loc["2020-06-01":"2021-12-31", "temperature"]
        self.assertLess(abs(values.mean()), 0.25)                    # season gone: mean near zero
        raw = self.series["S0"].loc["2020-06-01":"2021-12-31", "temperature"]
        self.assertGreater(raw.std(), 2 * values.std() * scales["temperature"] * 0.9)
        shifted = self.air.copy()
        mask = (shifted["station"] == "S0") & (shifted["date"] == "2021-03-10")
        shifted.loc[mask, "temperature"] += 10.0
        frames2, _ = air.anomalies(air.station_series(shifted), air.climatology(air.station_series(shifted)))
        delta = frames2["S0"].loc["2021-03-10", "temperature"] - frames["S0"].loc["2021-03-10", "temperature"]
        self.assertAlmostEqual(delta, 10.0 / scales["temperature"], places=6)

    def test_zero_iqr_channel_is_removed_not_rescaled(self):
        constant = self.air.copy()
        constant["co"] = 0.5
        series = air.station_series(constant)
        frames, scales = air.anomalies(series, air.climatology(series))
        self.assertIsNone(scales["co"])
        self.assertNotIn("co", frames["S0"].columns)

    def test_circular_distance_wraps_the_year(self):
        self.assertEqual(int(air.circular_distance(365, 3)), 4)


class Windows(unittest.TestCase):
    def test_past_window_excludes_today_and_needs_eighty_percent_coverage(self):
        series = pd.Series(np.arange(80, dtype=float), index=pd.date_range("2021-01-01", periods=80))
        mean = air.past_mean(series, 1, 7)
        self.assertAlmostEqual(mean.iloc[40], series.iloc[33:40].mean())
        changed = series.copy()
        changed.iloc[40] = 1e6
        self.assertEqual(air.past_mean(changed, 1, 7).iloc[40], mean.iloc[40])
        self.assertNotEqual(air.past_mean(changed, 0, 1).iloc[40], air.past_mean(series, 0, 1).iloc[40])
        sparse = series.copy()
        sparse.iloc[[34, 36]] = np.nan                      # 5 of 7 valid: below ceil(0.8 * 7) = 6
        self.assertTrue(np.isnan(air.past_mean(sparse, 1, 7).iloc[40]))
        sparse.iloc[36] = 36.0
        self.assertTrue(np.isfinite(air.past_mean(sparse, 1, 7).iloc[40]))

    def test_lead_window_is_the_future_only(self):
        series = pd.Series(np.arange(60, dtype=float), index=pd.date_range("2021-01-01", periods=60))
        lead = air.lead_mean(series, 7)
        self.assertAlmostEqual(lead.iloc[20], series.iloc[21:28].mean())
        self.assertTrue(np.isnan(lead.iloc[-3]))


if __name__ == "__main__":
    unittest.main()
