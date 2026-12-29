"""Alignment, placebo and leakage checks of the Wave 5 panel (synthetic)."""
from __future__ import annotations

import unittest

import numpy as np
import pandas as pd

from rhr_common import panels
from rhr_common.air import anomalies, climatology, station_series
from rhr_common.synthetic import world


class Splits(unittest.TestCase):
    def test_boundaries_and_gaps(self):
        dates = pd.Series(pd.to_datetime(["2021-12-30", "2021-12-31", "2022-01-01", "2022-06-29", "2022-06-30",
                                          "2022-07-01", "2024-09-16", "2024-09-17"]))
        self.assertEqual(panels.assign_split(dates).tolist(),
                         ["train", pd.NA, "validation", "validation", pd.NA, "test", "test", pd.NA])


class CustomSplits(unittest.TestCase):
    """``splits`` is a parameter: the default is the Wave 5 split, a longer train moves the train-only constants."""

    SPLITS = {"train": ("2020-05-28", "2022-03-30"), "validation": ("2022-04-01", "2022-06-29"),
              "test": ("2022-07-01", "2023-03-01")}

    @classmethod
    def setUpClass(cls):
        cls.garmin, cls.mapping, cls.air = world()

    def test_assign_split_honours_the_given_ranges(self):
        dates = pd.Series(pd.to_datetime(["2022-03-30", "2022-03-31", "2022-04-01", "2023-03-01", "2023-03-02"]))
        self.assertEqual(panels.assign_split(dates, self.SPLITS).tolist(),
                         ["train", pd.NA, "validation", "test", pd.NA])

    def test_default_argument_is_the_wave5_split(self):
        pd.testing.assert_frame_equal(panels.build_panel(self.garmin, self.mapping, self.air, panels.SPLITS),
                                      panels.build_panel(self.garmin, self.mapping, self.air))

    def test_longer_train_moves_personal_scales_and_heat_standardisation(self):
        default = panels.build_panel(self.garmin, self.mapping, self.air)
        custom = panels.build_panel(self.garmin, self.mapping, self.air, self.SPLITS)
        self.assertEqual(custom.loc[custom["split"] == "train", "date"].max(), pd.Timestamp("2022-03-30"))
        keys = ["participant_id", "date"]
        both = default.merge(custom, on=keys, suffixes=("_a", "_b"))
        self.assertFalse(np.allclose(both["g_steps_a"], both["g_steps_b"], equal_nan=True))
        train = custom[custom["split"] == "train"]
        self.assertAlmostEqual(train["heat_z"].mean(), 0.0, delta=0.05)
        self.assertAlmostEqual(train["heat_z"].std(), 1.0, delta=0.05)


class World(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.garmin, cls.mapping, cls.air = world()
        cls.panel = panels.build_panel(cls.garmin, cls.mapping, cls.air)
        frames, _ = anomalies(station_series(cls.air), climatology(station_series(cls.air)))
        cls.frames = frames

    def test_block_means_cover_exactly_the_lagged_days(self):
        row = self.panel[self.panel["date"] == pd.Timestamp("2021-03-10")].iloc[0]
        series = self.frames[row["station"]]["temperature"]
        for first, last in panels.BLOCKS:
            window = series.loc[pd.Timestamp("2021-03-10") - pd.Timedelta(days=last):
                                pd.Timestamp("2021-03-10") - pd.Timedelta(days=first)]
            self.assertAlmostEqual(row[f"cx_temperature_{first}_{last}"], window.mean(), places=9)

    def test_placebo_is_the_real_block_shifted_by_whole_weeks(self):
        table = panels.context_table(self.air)
        day = pd.Timestamp("2021-03-10")
        for m, shift in enumerate(panels.PLACEBO_SHIFTS, start=1):
            self.assertEqual(shift % 7, 0)
            now = table[(table["station"] == "S0") & (table["date"] == day)].iloc[0]
            then = table[(table["station"] == "S0") & (table["date"] == day - pd.Timedelta(days=shift))].iloc[0]
            for first, last in panels.BLOCKS:
                self.assertAlmostEqual(now[f"px{m}_co_{first}_{last}"], then[f"cx_co_{first}_{last}"], places=9)

    def test_nothing_after_the_origin_reaches_its_features(self):
        cut = pd.Timestamp("2022-02-01")
        garmin, air = self.garmin.copy(), self.air.copy()
        garmin.loc[pd.to_datetime(garmin["date"]) > cut, ["rhr", "steps", "stress", "sleep_hours"]] *= 1.7
        air.loc[pd.to_datetime(air["date"]) > cut, ["temperature", "pm25", "no2", "co"]] += 50.0
        changed = panels.build_panel(garmin, self.mapping, air)
        columns = [c for c in self.panel.columns if c.startswith(("cx_", "px", "ph", "g_", "dev", "scale", "heat_z"))]
        old = self.panel[self.panel["date"] <= cut].set_index(["participant_id", "date"])[columns]
        new = changed[changed["date"] <= cut].set_index(["participant_id", "date"])[columns].loc[old.index]
        pd.testing.assert_frame_equal(old, new)


    def test_heat_feature_is_standardised_on_train_only(self):
        train = self.panel[self.panel["split"] == "train"]
        self.assertAlmostEqual(train["heat_z"].mean(), 0.0, delta=0.05)
        self.assertAlmostEqual(train["heat_z"].std(), 1.0, delta=0.05)



if __name__ == "__main__":
    unittest.main()
