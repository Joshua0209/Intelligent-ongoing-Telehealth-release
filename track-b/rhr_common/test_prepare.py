"""Cleaning, air rule, static linkage, v1-equality guards, gate privacy and run lifecycle (synthetic data only)."""
from __future__ import annotations

import json
import unittest

import numpy as np
import pandas as pd

from rhr_common import air as air_v2
from rhr_common import garmin as garmin_v2
from rhr_common import prepare, synthetic
from rhr_common import static as static_v2
from rhr_common.garmin import BEHAVIOR_VARIABLES, clean_garmin, personal_anomalies
from rhr_common.panels import TRAIN_END


class GarminCleaning(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.raw = synthetic.make_garmin_raw(n_people=4)
        cls.clean = garmin_v2.clean_garmin_v2(cls.raw)

    def test_v1_columns_are_exactly_clean_garmin(self):
        reference = clean_garmin(self.raw)
        pd.testing.assert_frame_equal(self.clean[garmin_v2.V1_COLUMNS], reference, check_exact=True)

    def test_unknown_is_nan_never_zero(self):
        raw = self.raw.iloc[:5].copy()
        raw["minheartrateinbeatsperminute"] = [-1, 0, 50, 51, 52]
        raw["floorsclimbed"] = [-1, 0, 3, 4, 5]
        raw["highstressdurationinseconds"] = [-1, 3600, 7200, 0, 1800]
        raw["sleepdurationinseconds"] = [0, 25200, 25200, 25200, 25200]
        raw["deepsleepdurationinseconds"] = [3600, 3600, -5, 7200, 0]
        out = garmin_v2.clean_garmin_v2(raw)
        self.assertTrue(out["hr_min"].iloc[:2].isna().all() and out["hr_min"].iloc[2] == 50)
        self.assertTrue(np.isnan(out["floors"].iloc[0]) and out["floors"].iloc[1] == 0)
        self.assertTrue(np.isnan(out["high_stress_h"].iloc[0]))
        self.assertEqual(out["high_stress_h"].iloc[1], 1.0)                  # seconds -> hours
        self.assertTrue(np.isnan(out["sleep_deep_h"].iloc[0]))               # no sleep: stages unknown
        self.assertTrue(np.isnan(out["sleep_start_hour"].iloc[0]))
        self.assertTrue(np.isnan(out["sleep_deep_h"].iloc[2]) and out["sleep_deep_h"].iloc[4] == 0)

    def test_sleep_start_is_local_clock_hour_on_a_12_to_36_scale(self):
        # 15:30 UTC = 23:30 Taipei, 16:30 UTC = 00:30 next day (24.5), 04:00 UTC = 12:00 Taipei (12.0)
        epoch = pd.Series([1.6e9 // 86400 * 86400 + h * 3600 for h in (15.5, 16.5, 4.0)])
        np.testing.assert_allclose(garmin_v2.sleep_start_hour(epoch).to_numpy(), [23.5, 24.5, 12.0])
        self.assertTrue(self.clean["sleep_start_hour"].dropna().between(12, 36).all())
        self.assertTrue(garmin_v2.sleep_start_hour(pd.Series([0.0, -5.0, np.nan])).isna().all())

    def test_gp_anomalies_use_the_wave3_method(self):
        v1 = self.clean[garmin_v2.V1_COLUMNS]
        mine, scales = garmin_v2.personal_anomalies_for(v1, TRAIN_END, BEHAVIOR_VARIABLES)
        reference, reference_scales = personal_anomalies(v1, TRAIN_END)
        pd.testing.assert_frame_equal(mine, reference)
        self.assertEqual(scales, reference_scales)


class AirRule(unittest.TestCase):
    COLUMNS = ["station", "date_local", "parameter", "n_valid", "n_distinct_hours", "daily_mean_18h", "daily_min",
               "daily_max", "n_special", "rainfall_sum_available"]

    @classmethod
    def long(cls, rows) -> pd.DataFrame:
        frame = pd.DataFrame(rows, columns=cls.COLUMNS)
        frame["geo_valid_from"], frame["geo_valid_to"] = "2010-01-01", "2100-01-01"
        return frame

    def test_validity_rule_extremes_and_station_filter(self):
        d = pd.Timestamp("2018-01-05")
        rows = [("A", d, "AMB_TEMP", 24, 24, 20.0, 15.0, 25.0, 0, np.nan),
                ("A", d + pd.Timedelta(days=1), "AMB_TEMP", 17, 17, 21.0, 16.0, 26.0, 0, np.nan),
                ("A", d + pd.Timedelta(days=2), "AMB_TEMP", 18, 18, 22.0, 17.0, 27.0, 0, np.nan),
                ("A", d, "PM2.5", 24, 24, 11.0, 1.0, 20.0, 0, np.nan),
                ("A", d, "RH", 24, 24, 70.0, 50.0, 90.0, 0, np.nan),
                ("A", d, "NOx", 24, 24, 1.0, 1.0, 1.0, 0, np.nan),
                ("B", d, "AMB_TEMP", 24, 24, 99.0, 99.0, 99.0, 0, np.nan)]
        out = air_v2.build_air_v2([self.long(rows)], {"A"}).set_index("date")
        self.assertEqual(list(out.columns), air_v2.OUTPUT_COLUMNS[:1] + air_v2.OUTPUT_COLUMNS[2:])
        first, second, third = out.loc[d], out.loc[d + pd.Timedelta(days=1)], out.loc[d + pd.Timedelta(days=2)]
        self.assertEqual((first["temperature"], first["temp_min"], first["temp_max"]), (20.0, 15.0, 25.0))
        self.assertTrue(np.isnan(second["temperature"]) and np.isnan(second["temp_min"]))   # 17 valid hours
        self.assertEqual(third["temperature"], 22.0)                                        # 18 valid hours is enough
        self.assertEqual((first["pm25"], first["rh"]), (11.0, 70.0))
        self.assertTrue(np.isnan(first["no2"]) and np.isnan(first["wind_speed"]))
        self.assertEqual(out["location_changed"].sum(), 0)

    def test_rainfall_counts_no_rain_hours_as_zero_and_marks_partial_days(self):
        d = pd.Timestamp("2016-01-05")
        day = pd.Timedelta(days=1)
        rows = [("A", d, "RAINFALL", 24, 24, 0.0, 0.0, 9.0, 0, 12.5),               # complete numeric day
                ("A", d + day, "RAINFALL", 0, 24, np.nan, np.nan, np.nan, 24, np.nan),   # all NR: a dry day, 0 mm
                ("A", d + 2 * day, "RAINFALL", 10, 24, 0.0, 0.0, 9.0, 14, 3.0),    # NR + numeric hours
                ("A", d + 3 * day, "RAINFALL", 20, 20, 0.0, 0.0, 9.0, 0, 4.0),     # 20 known hours: lower bound
                ("A", d + 4 * day, "RAINFALL", 10, 10, 0.0, 0.0, 9.0, 5, 4.0),     # 15 known hours: invalid
                ("A", d + 5 * day, "AMB_TEMP", 24, 24, 20.0, 15.0, 25.0, 0, np.nan)]
        daily = air_v2.build_air_v2([self.long(rows)], {"A"})
        self.assertEqual(daily["rainfall"].iloc[:5].fillna(-1).tolist(), [12.5, 0.0, 3.0, 4.0, -1.0])
        self.assertEqual(daily.attrs["rainfall_lower_bound_station_days"], 1)

    def test_unmapped_stations_and_missing_station_fail(self):
        rows = [("B", pd.Timestamp("2018-01-05"), "AMB_TEMP", 24, 24, 1.0, 0.0, 2.0, 0, np.nan)]
        with self.assertRaises(ValueError):
            air_v2.build_air_v2([self.long(rows)], {"A"})

    def test_new_geo_version_after_base_years_is_flagged(self):
        rows = [("A", day, "AMB_TEMP", 24, 24, 20.0, 15.0, 25.0, 0, np.nan, version)
                for day, version in ((pd.Timestamp("2018-06-01"), "2010-01-01"), (pd.Timestamp("2021-06-01"), "2021-01-01"))]
        frame = pd.DataFrame(rows, columns=[*self.COLUMNS, "geo_valid_from"])
        frame["geo_valid_to"] = "2100-01-01"
        out = air_v2.build_air_v2([frame], {"A"})
        self.assertEqual(out["location_changed"].tolist(), [0, 1])


class StaticLinkage(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.wide = synthetic.make_wide(n_people=6)

    def test_export_is_whitelisted_numeric_and_never_contains_text(self):
        static, counts = static_v2.build_static(self.wide, {f"P{i:03d}" for i in range(6)})
        static_v2.assert_export_schema(static)
        self.assertNotIn("free_text_answer", static.columns)
        self.assertFalse(static.astype(str).apply(lambda column: column.str.contains("never exported")).any().any())
        self.assertEqual(counts["matched"], 4)                              # last two have no record
        self.assertEqual(counts["garmin_without_static"], 2)
        self.assertEqual(counts["unmatched_static_persons"], 1)             # the "UNKNOWN" record
        self.assertEqual(set(static["participant_id"]), {f"P{i:03d}" for i in range(4)})

    def test_columns_outside_the_whitelist_are_not_required_or_read(self):
        narrow = self.wide[static_v2.SOURCE_COLUMNS]
        static, _ = static_v2.build_static(narrow, {"P000"})
        self.assertEqual(list(static.columns), static_v2.encoded_columns())
        with self.assertRaises(KeyError):
            static_v2.build_static(narrow.drop(columns=["sex"]), {"P000"})

    def test_varying_values_and_conflicting_ids_are_counted(self):
        wide = self.wide.copy()
        wide["IDxx"] = wide["IDxx"].astype(object)
        mask = (wide["IDx"] == "P001").to_numpy()
        wide.loc[wide.index[mask][0], "age"] = "99"                         # varies within one person
        wide.loc[wide.index[(wide["IDx"] == "P002").to_numpy()][0], "IDxx"] = "P003"   # conflicting keys in one row
        static, counts = static_v2.build_static(wide, {f"P{i:03d}" for i in range(6)})
        self.assertEqual(counts["persons_varying_by_column"]["age"], 1)
        self.assertEqual(counts["ambiguous_rows"], 1)
        self.assertEqual(static.set_index("participant_id").loc["P001", "age"], 61.0)       # mode of the three rows

    def test_binary_columns_outside_zero_one_are_counted(self):
        wide = self.wide.copy()
        wide["sex"] = "2"
        _, counts = static_v2.build_static(wide, {"P000"})
        self.assertEqual(counts["binary_values_outside_0_1_by_column"]["sex"], 1)


class V1Equality(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.inputs = synthetic.cached_inputs(0)

    def test_equal_tables_pass_and_report_counts(self):
        report = prepare.v1_equality(self.inputs.garmin_v2, self.inputs.air_v2, self.inputs.garmin, self.inputs.air)
        self.assertEqual(report["garmin"]["cell_mismatches"], 0)
        self.assertEqual(report["air"]["rows_only_in_v1"], 0)

    def test_value_mismatch_fires(self):
        garmin = self.inputs.garmin.copy()
        row = garmin["rhr"].first_valid_index()
        garmin.loc[row, "rhr"] += 1e-6
        with self.assertRaises(prepare.V1Mismatch):
            prepare.v1_equality(self.inputs.garmin_v2, self.inputs.air_v2, garmin, self.inputs.air)
        air = self.inputs.air.copy()
        air.loc[air["temperature"].first_valid_index(), "temperature"] += 1e-6
        with self.assertRaises(prepare.V1Mismatch):
            prepare.v1_equality(self.inputs.garmin_v2, self.inputs.air_v2, self.inputs.garmin, air)

    def test_known_in_one_table_only_and_missing_rows_fire(self):
        garmin = self.inputs.garmin.copy()
        garmin.loc[garmin["rhr"].first_valid_index(), "rhr"] = np.nan
        with self.assertRaises(prepare.V1Mismatch):
            prepare.v1_equality(self.inputs.garmin_v2, self.inputs.air_v2, garmin, self.inputs.air)
        with self.assertRaises(prepare.V1Mismatch):                          # v2 lacks a v1 garmin row
            prepare.v1_equality(self.inputs.garmin_v2.iloc[1:], self.inputs.air_v2, self.inputs.garmin, self.inputs.air)
        extra = self.inputs.air_v2.iloc[1:]
        with self.assertRaises(prepare.V1Mismatch):                          # v2 lacks a v1 air row
            prepare.v1_equality(self.inputs.garmin_v2, extra, self.inputs.garmin, self.inputs.air)

    def test_extra_v2_air_rows_are_allowed_but_garmin_rows_must_match_exactly(self):
        air_v1 = self.inputs.air.iloc[1:]
        report = prepare.v1_equality(self.inputs.garmin_v2, self.inputs.air_v2, self.inputs.garmin, air_v1)
        self.assertEqual(report["air"]["rows_only_in_v2"], 1)
        with self.assertRaises(prepare.V1Mismatch):
            prepare.v1_equality(self.inputs.garmin_v2, self.inputs.air_v2, self.inputs.garmin.iloc[1:], self.inputs.air)


class GateAndLifecycle(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.inputs = synthetic.cached_inputs(0)

    def test_gate_report_has_counts_only_and_withholds_small_cells(self):
        report, _ = prepare.gate_counts(self.inputs)
        text = json.dumps(report, default=str)
        for person in self.inputs.garmin_v2["participant_id"].unique():
            self.assertNotIn(f'"{person}"', text)
        self.assertEqual(report["wave5_equality"], "passed")
        self.assertTrue(all(v == "<10" or v >= 10 for v in report["static_persons_with_value"].values()))
        small = prepare._withhold(9)
        self.assertEqual((small, prepare._withhold(10)), ("<10", 10))
        for family in report["families"].values():
            for split in ("train", "validation", "test"):
                if family["columns"]:
                    self.assertTrue(0.0 <= family[split]["mean_missing_rate"] <= 1.0)




if __name__ == "__main__":
    unittest.main()
