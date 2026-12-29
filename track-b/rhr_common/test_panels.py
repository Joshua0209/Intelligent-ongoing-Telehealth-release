"""Leakage, scale, placebo, cohort and construction checks of the v2 feature library (synthetic data only)."""
from __future__ import annotations

import unittest

import numpy as np
import pandas as pd

from rhr_common import environment, panels
from rhr_common.air import anomalies, climatology, station_series
from rhr_common.panels import TRAIN_END
from rhr_common.synthetic import cached_inputs

CUT = pd.Timestamp("2022-02-01")


def perturb(inputs: panels.Inputs, after: pd.Timestamp, before: pd.Timestamp | None = None) -> panels.Inputs:
    """Multiply every numeric Garmin and air value dated in ``(after, before]`` by a random factor > 1."""
    rng = np.random.default_rng(5)

    def scaled(frame, skip):
        frame = frame.copy()
        mask = frame["date"] > after
        if before is not None:
            mask &= frame["date"] <= before
        columns = [c for c in frame.columns if c not in skip]
        frame.loc[mask, columns] = frame.loc[mask, columns] * rng.uniform(1.1, 1.5, (int(mask.sum()), len(columns)))
        return frame

    return inputs.with_data(garmin_v2=scaled(inputs.garmin_v2, ("participant_id", "date")),
                            air_v2=scaled(inputs.air_v2, ("station", "date", "location_changed")))


def label_columns(panel: pd.DataFrame) -> list[str]:
    return [c for c in panel.columns if c in ("delta", "y3", "y5") or c.startswith("eo_")]


class Fixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.inputs = cached_inputs(0)
        cls.panel = panels.extended_panel(cls.inputs)
        cls.table, cls.info = environment.environment_table(cls.inputs.air_v2)


class Wave5Consistency(Fixture):
    def test_keys_and_wave5_columns_identical(self):
        panels.assert_wave5_equal(self.panel, self.inputs)
        self.assertFalse(self.panel.duplicated(["participant_id", "date"]).any())

    def test_families_cover_expected_prefixes_without_overlap(self):
        fam = panels.families(self.panel)
        for name in ("S", "G", "P90", "P180", "Gp", "V", "C", "X", "E", "Ep1092", "Ep1456", "Ep1820", "EO", "Z"):
            self.assertTrue(fam[name], name)
        new = [c for n in ("Gp", "V", "C", "X", "E", "Ep1092", "Ep1456", "Ep1820", "EO", "Z") for c in fam[n]]
        self.assertEqual(len(new), len(set(new)))
        self.assertTrue(all(c.startswith("eo_") for c in fam["EO"]))
        self.assertFalse(any(c.startswith("eo_") for n, cols in fam.items() if n != "EO" for c in cols))

    def test_unlabelled_origins_are_extra_rows_with_unchanged_features(self):
        full = panels.extended_panel(self.inputs, require_label=False)
        keys = ["participant_id", "date"]
        self.assertGreater(len(full), len(self.panel))
        extra = full.merge(self.panel[keys], on=keys, how="left", indicator=True)
        extra = extra[extra["_merge"] == "left_only"]
        self.assertTrue(extra["delta"].isna().all())
        common = full.merge(self.panel[keys], on=keys, how="inner")
        columns = [c for c in self.panel.columns if c not in keys]
        pd.testing.assert_frame_equal(common[columns].reset_index(drop=True), self.panel[columns].reset_index(drop=True),
                                      check_exact=False, rtol=1e-12, atol=1e-12)

    def test_single_station_rule_and_static_join(self):
        persons = set(self.panel["participant_id"])
        self.assertEqual(len(persons), self.inputs.garmin_v2["participant_id"].nunique() - 1)   # two-station person out
        row = self.panel.iloc[0]
        static = self.inputs.static.set_index("participant_id").loc[row["participant_id"]]
        self.assertAlmostEqual(row["z_age"], static["age"])
        without = self.panel[~self.panel["participant_id"].isin(self.inputs.static["participant_id"])]
        self.assertTrue(len(without) and without["z_age"].isna().all())


class Leakage(Fixture):
    def test_nothing_after_the_origin_reaches_its_features(self):
        changed = panels.extended_panel(perturb(self.inputs, CUT))
        keys = ["participant_id", "date"]
        a = self.panel[self.panel["date"] <= CUT].reset_index(drop=True)
        b = changed[changed["date"] <= CUT].reset_index(drop=True)
        self.assertTrue(a[keys].equals(b[keys]))
        drop = set(label_columns(a))
        columns = [c for c in a.columns if c not in drop]
        pd.testing.assert_frame_equal(a[columns], b[columns], check_exact=False, rtol=1e-9, atol=1e-9)
        eo = [c for c in a.columns if c.startswith("eo_")]
        before = a["date"] < CUT
        pd.testing.assert_frame_equal(a.loc[before, eo], b.loc[before, eo], check_exact=False, rtol=1e-9)
        at = a["date"] == CUT
        self.assertFalse(np.allclose(a.loc[at, eo].to_numpy(dtype=float), b.loc[at, eo].to_numpy(dtype=float),
                                     equal_nan=True))


    def test_scales_and_thresholds_are_train_only(self):
        base = panels.fit_info(self.inputs)
        after = panels.fit_info(perturb(self.inputs, TRAIN_END))
        for key in ("gp_scales", "g_scales", "env_scales", "env_thresholds"):
            self.assertEqual(base[key], after[key], key)
        inside = panels.fit_info(perturb(self.inputs, pd.Timestamp("2020-07-01"), TRAIN_END))
        self.assertNotEqual(base["gp_scales"], inside["gp_scales"])
        self.assertNotEqual(base["env_thresholds"], inside["env_thresholds"])


class CustomSplit(Fixture):
    """A longer train (used by Wave 12) must move every train-only constant with it and leave other rows alone."""

    SPLITS = {"train": ("2020-05-28", "2022-03-30"), "validation": ("2022-04-01", "2022-06-29"),
              "test": ("2022-07-01", "2023-03-01")}
    TRAIN_END = pd.Timestamp("2022-03-30")

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.custom = panels.extended_panel(cls.inputs, splits=cls.SPLITS)

    def test_rows_fall_in_the_requested_ranges(self):
        self.assertEqual(set(self.custom["split"]), set(self.SPLITS))
        for name, (low, high) in self.SPLITS.items():
            dates = self.custom.loc[self.custom["split"] == name, "date"]
            self.assertTrue(dates.between(pd.Timestamp(low), pd.Timestamp(high)).all(), name)
            self.assertGreater(len(dates), 0, name)
        self.assertFalse(self.custom.duplicated(["participant_id", "date"]).any())

    def test_default_split_is_unchanged_by_the_parameter(self):
        pd.testing.assert_frame_equal(panels.extended_panel(self.inputs, splits=panels.SPLITS), self.panel)

    def test_scales_follow_the_new_train_end(self):
        base = panels.fit_info(self.inputs, self.SPLITS)
        self.assertEqual(base["train_end"], "2022-03-30")
        after = panels.fit_info(perturb(self.inputs, self.TRAIN_END), self.SPLITS)
        for key in ("gp_scales", "g_scales"):
            self.assertEqual(base[key], after[key], key)
        inside = panels.fit_info(perturb(self.inputs, pd.Timestamp("2021-12-30"), self.TRAIN_END), self.SPLITS)
        self.assertNotEqual(base["gp_scales"], inside["gp_scales"])
        self.assertNotEqual(base["g_scales"], inside["g_scales"])

    def test_features_up_to_train_end_ignore_later_data(self):
        later = panels.extended_panel(perturb(self.inputs, self.TRAIN_END), splits=self.SPLITS)
        fam = panels.families(self.custom)
        columns = ["participant_id", "date", *fam["S"], *fam["G"], *fam["Gp"], "heat_z"]
        a = self.custom[self.custom["date"] <= self.TRAIN_END][columns].reset_index(drop=True)
        b = later[later["date"] <= self.TRAIN_END][columns].reset_index(drop=True)
        pd.testing.assert_frame_equal(a, b, check_exact=False, rtol=1e-9, atol=1e-9)


class CohortSignal(unittest.TestCase):
    @staticmethod
    def frame(values: dict, days: int = 4) -> pd.DataFrame:
        rows = []
        for person, level in values.items():
            for d in range(days):
                rows.append({"participant_id": person, "date": pd.Timestamp("2022-03-01") + pd.Timedelta(days=d),
                             "dev0": level})
        return pd.DataFrame(rows)

    def test_leave_one_out_excludes_self(self):
        values = {"a": 0.0, "b": 4.0, "c": 6.0, "d": 1.0, "e": 2.0, "f": 3.0}
        out = panels.cohort_features(self.frame(values), pd.Series(dtype=object))
        a = out[out["participant_id"] == "a"].iloc[-1]
        self.assertAlmostEqual(a["x_mean"], np.mean([4.0, 6.0, 1.0, 2.0, 3.0]))
        self.assertAlmostEqual(a["x_frac3"], 3 / 5)                      # b, c, f at or above 3
        self.assertAlmostEqual(a["x_frac5"], 1 / 5)
        self.assertEqual(a["x_n"], 5)
        changed = dict(values, a=50.0)
        again = panels.cohort_features(self.frame(changed), pd.Series(dtype=object))
        a2 = again[again["participant_id"] == "a"].iloc[-1]
        b2 = again[again["participant_id"] == "b"].iloc[-1]
        b = out[out["participant_id"] == "b"].iloc[-1]
        self.assertAlmostEqual(a2["x_mean"], a["x_mean"])                # own value never enters own signal
        self.assertNotAlmostEqual(b2["x_mean"], b["x_mean"])

    def test_nan_below_five_others_and_below_three_same_station(self):
        five = self.frame({p: 1.0 for p in "abcde"})                      # 4 others each
        out = panels.cohort_features(five, pd.Series(dtype=object))
        self.assertTrue(out["x_mean"].isna().all() and (out["x_n"] == 4).all())
        six = self.frame({p: 1.0 for p in "abcdef"})
        out = panels.cohort_features(six, pd.Series(dtype=object))
        self.assertTrue(out["x_mean"].notna().all())
        stations = pd.Series({"a": "u", "b": "u", "c": "u", "d": "v", "e": "v", "f": "v"})
        out = panels.cohort_features(six, stations)
        self.assertTrue(out["xs_mean"].isna().all())                      # 2 same-station others
        four = panels.cohort_features(self.frame({p: 1.0 for p in "abcd"}), pd.Series({p: "u" for p in "abcd"}))
        self.assertTrue(four["xs_mean"].notna().all() and (four["xs_n"] == 3).all())

    def test_unknown_dev0_is_not_counted_and_three_day_mean(self):
        values = {p: 1.0 for p in "abcdefg"}
        frame = self.frame(values)
        frame.loc[(frame["participant_id"] == "g") & (frame["date"] == frame["date"].min()), "dev0"] = np.nan
        out = panels.cohort_features(frame, pd.Series(dtype=object))
        first = out[(out["participant_id"] == "a") & (out["date"] == frame["date"].min())].iloc[0]
        self.assertEqual(first["x_n"], 5)
        a = out[out["participant_id"] == "a"].reset_index(drop=True)
        self.assertAlmostEqual(a.loc[2, "x_mean_3d"], a.loc[0:2, "x_mean"].mean())


class RhrDynamics(unittest.TestCase):
    def test_hand_computed_sequence(self):
        dev = [0, 0, 4, 0, 0, 5, 6, 0, 0, 0, np.nan, 0]
        group = pd.DataFrame({"rhr": [60.0 + i for i in range(12)], "dev0": dev})
        group.loc[10, "rhr"] = np.nan
        out = panels._dynamics(group)
        self.assertTrue(out["v_since3"].iloc[:2].isna().all())
        self.assertEqual(out["v_since3_seen"].tolist(), [0, 0] + [1] * 10)
        self.assertEqual(out["v_since3"].iloc[2:].tolist(), [0, 1, 2, 0, 0, 1, 2, 3, 4, 5])
        self.assertEqual(out["v_run3"].tolist(), [0, 0, 1, 0, 0, 1, 2, 0, 0, 0, 0, 0])
        self.assertEqual(out["v_dev_max7"].iloc[6], 6.0)
        self.assertAlmostEqual(out["v_rhr_slope7"].iloc[6], 1.0)
        self.assertEqual(out["v_miss7"].iloc[11], 1.0)
        self.assertAlmostEqual(out["v_dev_sd7"].iloc[6], pd.Series(dev[:7]).std())

    def test_cap_and_sparse_slope(self):
        dev = [5.0] + [0.0] * 120
        out = panels._dynamics(pd.DataFrame({"rhr": [60.0] * 121, "dev0": dev}))
        self.assertEqual(out["v_since3"].iloc[100], 90.0)
        sparse = pd.DataFrame({"rhr": [60, np.nan, np.nan, 62, np.nan, np.nan, 64], "dev0": [0.0] * 7})
        self.assertTrue(np.isnan(panels._dynamics(sparse)["v_rhr_slope7"].iloc[6]))   # only 3 valid days


class Calendar(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.calendar = panels.load_calendar()

    def test_calendar_facts_of_t_and_t_plus_one(self):
        dates = pd.Series(pd.to_datetime(["2022-01-30", "2022-06-15", "2021-09-11", "2022-12-31"]))
        out = panels._calendar_columns(dates, self.calendar)
        self.assertEqual(out["c_holiday_t1"].tolist(), [1.0, 0.0, 0.0, 1.0])      # 除夕, none, 颱風 Sunday, 元旦 holiday
        self.assertEqual(out["c_holiday_t0"].iloc[0], 0.0)
        self.assertEqual(out["c_lny_days"].tolist()[0], 1.0)                      # 初一 is one day after t+1 = 除夕
        self.assertEqual(out["c_lny_days"].tolist()[1], -14.0)                    # clipped
        self.assertEqual(out["c_typhoon_t1"].tolist(), [0.0, 0.0, 1.0, 0.0])
        self.assertAlmostEqual(out["c_doy_sin"].iloc[3], np.sin(2 * np.pi * 1 / 365.25))   # t+1 = 2023-01-01

    def test_make_up_workday_is_not_a_holiday_and_days_table(self):
        days = panels.calendar_days(self.calendar).set_index("date")
        saturday = pd.Timestamp(self.calendar["makeup_workdays"][0])
        self.assertEqual(saturday.day_of_week, 5)
        self.assertEqual(days.loc[saturday, ["off_day", "holiday", "makeup_workday"]].tolist(), [0.0, 0.0, 1.0])
        self.assertEqual(days["lny_day"].sum(), 6)
        self.assertEqual(days.loc["2024-10-31", "typhoon"], 1.0)
        self.assertEqual(days.index.min(), pd.Timestamp("2019-01-01"))
        self.assertEqual(days.index.max(), pd.Timestamp("2024-12-31"))

    def test_unavailable_typhoon_list_gives_nan_and_no_column(self):
        calendar = dict(self.calendar, typhoon={"available": False})
        self.assertTrue(panels.calendar_days(calendar)["typhoon"].isna().all())
        out = panels._calendar_columns(pd.Series(pd.to_datetime(["2022-01-30"])), calendar)
        self.assertNotIn("c_typhoon_t1", out.columns)


class Environment(Fixture):
    def test_anomalies_equal_wave5_method_on_v1_channels(self):
        series = station_series(self.inputs.air)
        reference, scales = anomalies(series, climatology(series))
        mine, my_scales, _ = environment.channel_anomalies(environment.station_frames(self.inputs.air_v2))
        for channel in ("temperature", "pm25", "no2", "co"):
            self.assertAlmostEqual(my_scales[channel], scales[channel], places=12)
            for station in reference:
                np.testing.assert_allclose(mine[station][channel].to_numpy(), reference[station][channel].to_numpy(),
                                           rtol=1e-12, atol=1e-12, equal_nan=True)

    def test_block_means_equal_wave5_context_columns(self):
        for first, last in environment.BLOCKS:
            np.testing.assert_allclose(self.panel[f"e_temperature_{first}_{last}"].to_numpy(dtype=float),
                                       self.panel[f"cx_temperature_{first}_{last}"].to_numpy(dtype=float),
                                       rtol=1e-12, atol=1e-12, equal_nan=True)

    def test_event_features_follow_their_definitions(self):
        station = "S1"
        air = self.inputs.air_v2[self.inputs.air_v2["station"] == station].set_index("date")
        row = self.table[(self.table["station"] == station) & (self.table["date"] == "2021-07-15")].iloc[0]
        day = pd.Timestamp("2021-07-15")
        self.assertAlmostEqual(row["e_temp_drop1"], air.loc[day - pd.Timedelta(days=1), "temperature"]
                               - air.loc[day, "temperature"])
        self.assertAlmostEqual(row["e_temp_drop3"], air.loc[day - pd.Timedelta(days=3), "temperature"]
                               - air.loc[day, "temperature"])
        self.assertAlmostEqual(row["e_diurnal"], air.loc[day, "temp_max"] - air.loc[day, "temp_min"])
        anomaly = self.table[self.table["station"] == station].set_index("date")["env_temperature"]
        heat = self.info["thresholds"]["heat"]
        run, cursor = 0, day
        while cursor in anomaly.index and anomaly[cursor] >= heat:
            run, cursor = run + 1, cursor - pd.Timedelta(days=1)
        self.assertEqual(row["e_heat_run"], run)
        self.assertLessEqual(self.info["thresholds"]["cold"], heat)

    def test_run_length_breaks_on_unknown_days(self):
        flag = pd.Series([True, True, np.nan, True, False, True, True, True])
        self.assertEqual(environment.run_length(flag).tolist(), [1, 2, 0, 1, 0, 1, 2, 3])

    def test_apparent_temperature_reference_value(self):
        value = environment.apparent_temperature(pd.Series([25.0]), pd.Series([50.0])).iloc[0]
        self.assertAlmostEqual(value, 26.21, places=2)                    # Steadman: 25 + 0.33 * 15.79 - 4

    def test_rainfall_is_log1p_anomaly_and_zero_iqr_channel_is_dropped(self):
        frames = environment.station_frames(self.inputs.air_v2)
        raw = self.inputs.air_v2[self.inputs.air_v2["station"] == "S0"].set_index("date")["rainfall"]
        np.testing.assert_allclose(frames["S0"]["channels"]["rainfall"].dropna().to_numpy(),
                                   np.log1p(raw.dropna()).to_numpy())
        air = self.inputs.air_v2.assign(so2=1.0)                          # constant: zero IQR everywhere
        _, info = environment.environment_table(air)
        self.assertIsNone(info["scales"]["so2"])
        self.assertNotIn("so2", info["channels_kept"])

    def test_placebo_is_the_real_value_shifted_by_whole_weeks(self):
        table = self.table.set_index(["station", "date"])
        day = pd.Timestamp("2022-03-10")
        for shift in environment.PLACEBO_SHIFTS:
            self.assertEqual(shift % 7, 0)
            then = day - pd.Timedelta(days=shift)
            for name in ("e_pm25_7_13", "e_heat_run", "e_apptemp_0_1", "env_temperature", "env_rainfall"):
                moved = name.replace("env_", f"envp{shift}_", 1) if name.startswith("env_") else f"ep{shift}_" + name[2:]
                a, b = table.loc[("S2", day), moved], table.loc[("S2", then), name]
                self.assertTrue((np.isnan(a) and np.isnan(b)) or a == b, (shift, name))
        row = self.panel.iloc[len(self.panel) // 2]
        real = table.loc[(row["station"], row["date"] - pd.Timedelta(days=1456)), "e_pm25_0_1"]
        np.testing.assert_allclose(row["ep1456_pm25_0_1"], real, equal_nan=True)




if __name__ == "__main__":
    unittest.main()
