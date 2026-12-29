"""Statistics checks on hand-built arrays; no data files, no network."""
import unittest

import numpy as np

from . import agreement as ag


def _pairs(sensor, station, day=None, hour=None):
    n = len(sensor)
    return ag.make_pairs(sensor, station, np.zeros(n, int) if day is None else day, np.zeros(n, int) if hour is None else hour)


class DewPointTest(unittest.TestCase):
    def test_known_value_and_saturation(self):
        self.assertAlmostEqual(float(ag.dew_point(20.0, 50.0)), 9.257, places=2)
        np.testing.assert_allclose(ag.dew_point(np.array([5.0, 30.0]), np.array([100.0, 100.0])), [5.0, 30.0])

    def test_missing_and_non_positive_humidity_are_nan(self):
        out = ag.dew_point(np.array([20.0, np.nan, 20.0, 20.0]), np.array([50.0, 50.0, 0.0, np.nan]))
        self.assertTrue(np.isfinite(out[0]))
        self.assertTrue(np.isnan(out[1:]).all())


class CorrelationTest(unittest.TestCase):
    def test_spearman_averages_ties(self):
        self.assertAlmostEqual(ag.spearman(np.array([1.0, 2, 2, 3]), np.array([1.0, 3, 2, 4])), 4.5 / np.sqrt(22.5), places=9)

    def test_constant_series_has_no_correlation(self):
        self.assertIsNone(ag.pearson(np.ones(10), np.arange(10.0)))


class PointStatsTest(unittest.TestCase):
    def test_constant_offset_is_all_bias(self):
        station = np.linspace(10, 25, 60)
        stats = ag.point_stats(_pairs(station + 1.5, station), "temp_c")
        self.assertEqual((stats["n"], stats["bias"], stats["sd_diff"], stats["mae"], stats["rmse"]), (60, 1.5, 0.0, 1.5, 1.5))
        self.assertEqual((stats["pearson_r"], stats["slope"], stats["intercept"]), (1.0, 1.0, 1.5))
        self.assertEqual((stats["share_within_tight"], stats["share_within_loose"], stats["share_beyond_far"]), (0.0, 1.0, 0.0))

    def test_rmse_splits_into_bias_and_spread(self):
        rng = np.random.default_rng(1)
        station = rng.uniform(10, 30, 500)
        sensor = station + 0.8 + rng.normal(0, 0.6, 500)
        stats = ag.point_stats(_pairs(sensor, station), "temp_c")
        n = stats["n"]  # the reported SD uses n - 1, so the split carries a factor (n - 1) / n
        self.assertAlmostEqual(stats["rmse"] ** 2, stats["bias"] ** 2 + stats["sd_diff"] ** 2 * (n - 1) / n, places=3)
        self.assertAlmostEqual(stats["loa_high"] - stats["bias"], 1.96 * stats["sd_diff"], places=3)

    def test_pairs_drop_rows_missing_on_either_side(self):
        pairs = _pairs([1.0, np.nan, 3.0, 4.0], [1.0, 2.0, np.nan, 4.5])
        self.assertEqual(pairs.n, 2)

    def test_rh_uses_its_own_thresholds(self):
        station = np.full(60, 60.0)
        stats = ag.point_stats(_pairs(station + 8, station), "rh_pct")
        self.assertEqual((stats["share_within_tight"], stats["share_within_loose"]), (0.0, 1.0))


class DayBlockCiTest(unittest.TestCase):
    def test_sufficient_statistics_match_direct_computation(self):
        rng = np.random.default_rng(3)
        day = np.repeat(np.arange(4), 30)
        station = rng.uniform(10, 25, 120)
        sensor = station * 0.9 + 2 + rng.normal(0, 0.5, 120)
        pairs = _pairs(sensor, station, day)

        class Fixed:
            def integers(self, low, high, size):
                return np.array([[0, 0, 2, 3]])

        ci = ag.day_block_ci(pairs, Fixed(), repetitions=1)
        weights = np.array([2, 0, 1, 1])[day]  # the resample [0, 0, 2, 3] as per-day counts
        s, t = np.repeat(sensor, weights), np.repeat(station, weights)
        d = s - t
        self.assertEqual(ci["bias"], [round(d.mean(), 4)] * 2)
        self.assertEqual(ci["mae"], [round(np.abs(d).mean(), 4)] * 2)
        self.assertEqual(ci["rmse"], [round(np.sqrt((d * d).mean()), 4)] * 2)
        self.assertEqual(ci["pearson_r"], [round(np.corrcoef(s, t)[0, 1], 4)] * 2)

    def test_interval_covers_the_day_mean_and_widens_with_day_variation(self):
        day = np.repeat(np.arange(7), 24)
        station = np.tile(np.linspace(10, 20, 24), 7)
        steady = ag.day_block_ci(_pairs(station + 1.0, station, day), np.random.default_rng(0))
        self.assertEqual(steady["bias"], [1.0, 1.0])
        offsets = np.repeat([0.0, 1, 2, 3, 4, 5, 6], 24)
        varied = ag.day_block_ci(_pairs(station + offsets, station, day), np.random.default_rng(0))
        low, high = varied["bias"]
        self.assertLess(low, 3.0)
        self.assertGreater(high, 3.0)
        self.assertGreater(high - low, 1.0)

    def test_correlation_interval_is_withheld_when_many_resamples_have_no_variance(self):
        day = np.repeat(np.arange(3), 30)  # the sensor only varies on day 0: a resample of days 1 and 2 only has no r
        station = np.tile(np.linspace(10, 20, 30), 3)
        sensor = np.where(day == 0, station, 15.0)
        ci = ag.day_block_ci(_pairs(sensor, station, day), np.random.default_rng(0))
        self.assertIsNone(ci["pearson_r"])
        self.assertIsNotNone(ci["bias"])

    def test_fewer_than_three_days_gives_no_interval(self):
        day = np.repeat([0, 1], 30)
        station = np.linspace(10, 20, 60)
        ci = ag.day_block_ci(_pairs(station + 1, station, day), np.random.default_rng(0))
        self.assertIsNone(ci["bias"])
        self.assertEqual(ci["days"], 2)

    def test_cell_seed_is_stable_and_cell_specific(self):
        self.assertEqual(ag.cell_seed("a", "b"), ag.cell_seed("a", "b"))
        self.assertNotEqual(ag.cell_seed("a", "b"), ag.cell_seed("a", "c"))


class BandsAndRangeTest(unittest.TestCase):
    def test_bands_wrap_midnight_and_gate_small_cells(self):
        hour = np.array([22, 23, 0, 5, 6, 9, 10, 15, 16, 21] * 6)
        station = np.zeros(60)
        stats = ag.band_stats(_pairs(station + 1.0, station, hour=hour))
        self.assertEqual({k: v["n"] for k, v in stats.items()}, {"night": 24, "morning": 12, "midday": 12, "evening": 12})
        self.assertTrue(all(v["bias"] == 1.0 for v in stats.values()))
        few = ag.band_stats(_pairs(station[:11] + 1, station[:11], hour=np.full(11, 3)))
        self.assertEqual(few["night"]["withheld"], "n<12")

    def test_daily_range_needs_enough_hours_and_days(self):
        day = np.repeat(np.arange(4), 24)
        base = np.tile(np.linspace(10, 20, 24), 4)
        stats = ag.daily_range_stats(_pairs(base * 0.5 + 3, base, day))
        self.assertEqual(stats["days"], 4)
        self.assertAlmostEqual(stats["range_ratio_median"], 0.5, places=4)
        self.assertAlmostEqual(stats["range_diff_median"], -5.0, places=4)
        thin = ag.daily_range_stats(_pairs(base[:48] + 1, base[:48], day[:48]))
        self.assertIn("withheld", thin)


class StationSpreadTest(unittest.TestCase):
    def test_versus_primary_and_across(self):
        base = np.linspace(10, 20, 100)
        series = {"p": base, "a": base + 0.5, "b": base - 1.0, "c": base + 0.0}
        out = ag.station_spread(series, "p")
        self.assertEqual(out["versus_primary"]["a"]["median_abs"], 0.5)
        self.assertEqual(out["versus_primary"]["b"]["median_abs"], 1.0)
        self.assertEqual(out["across"]["median_range"], 1.5)

    def test_across_needs_four_stations_at_a_stamp(self):
        base = np.linspace(10, 20, 100)
        out = ag.station_spread({"p": base, "a": base + 1, "b": base - 1}, "p")
        self.assertEqual(out["across"]["withheld"], f"n<{ag.MIN_PAIRS}")


if __name__ == "__main__":
    unittest.main()
