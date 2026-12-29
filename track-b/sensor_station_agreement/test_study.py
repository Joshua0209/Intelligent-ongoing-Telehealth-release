"""End-to-end checks on synthetic data with a planted offset, delay, gaps and a failing primary station."""
import copy
import unittest
from datetime import date

import numpy as np

from . import agreement as ag
from . import report, station, study, synthetic

STATION_OFFSET = {"466920": 0.0, "C0AH10": 0.3, "C0AC70": -0.3, "C0AC80": 0.6, "C0AH70": -0.6}
BASE_TEMP = synthetic.diurnal(20.0, 6.0)
BASE_RH = synthetic.diurnal(65.0, -12.0)


def _stations(null_primary_from_hour=None):
    def temp(sid, epoch):
        if null_primary_from_hour is not None and sid == "466920" and (epoch // 3600) % 24 >= null_primary_from_hour:
            return None
        return BASE_TEMP(epoch) + STATION_OFFSET[sid]
    return synthetic.station_payloads(temp, lambda sid, epoch: BASE_RH(epoch))


def _cell(public, device, variable, reference="466920", window="primary"):
    found = [c for c in public["cells"] if (c["device"], c["variable"], c["reference"], c["window"]) ==
             (device, variable, reference, window)]
    assert len(found) == 1
    return found[0]


class PlantedOffsetTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        sensors = {"uno-01": (lambda e: BASE_TEMP(e) + 1.5, lambda e: BASE_RH(e) * 0.9),
                   "uno-002": (synthetic.diurnal(20.0, 6.0, shift_s=2 * 3600), lambda e: BASE_RH(e))}
        cls.private, cls.public = study.analyze(synthetic.sensor_snapshot(sensors), _stations())

    def test_recovers_the_planted_temperature_offset(self):
        cell = _cell(self.public, "uno-01", "temp_c")
        self.assertEqual(cell["n"], 168)
        self.assertAlmostEqual(cell["bias"], 1.5, places=2)
        self.assertAlmostEqual(cell["mae"], 1.5, places=2)
        self.assertLess(cell["sd_diff"], 0.01)
        self.assertEqual(cell["ci"]["days"], 7)
        low, high = cell["ci"]["bias"]
        self.assertLessEqual(low, 1.5 + 0.01)
        self.assertGreaterEqual(high, 1.5 - 0.01)

    def test_relative_humidity_bias_follows_the_planted_scale(self):
        self.assertLess(abs(_cell(self.public, "uno-002", "rh_pct")["bias"]), 0.1)  # same RH, only temperature delayed
        self.assertLess(_cell(self.public, "uno-01", "rh_pct")["bias"], -4.0)  # 0.9 x RH is a negative bias

    def test_a_phase_shifted_sensor_keeps_its_daily_range(self):
        cell = _cell(self.public, "uno-002", "temp_c")
        self.assertAlmostEqual(cell["daily_range"]["range_ratio_median"], 1.0, places=1)

    def test_median_reference_and_station_spread(self):
        median = _cell(self.public, "uno-01", "temp_c", reference=study.MEDIAN_REFERENCE)
        self.assertAlmostEqual(median["bias"], 1.5, places=2)  # offsets are symmetric around the primary
        spread = self.public["station_spread"]["temp_c"]
        self.assertAlmostEqual(spread["versus_primary"]["C0AC80"]["median_abs"], 0.6, places=2)
        self.assertAlmostEqual(spread["across"]["median_range"], 1.2, places=2)

    def test_summary_is_complete_and_publishable_without_hourly_rows(self):
        self.assertEqual(self.public["status"], "complete")
        self.assertEqual((self.public["primary_cells_released"], self.public["primary_cells_total"]), (6, 6))
        report.assert_publishable(self.public)
        self.assertIn("uno-01", report.render(self.public))
        self.assertIn("sensor_primary", self.private)
        self.assertNotIn("sensor_primary", self.public)

    def test_cells_are_reproducible(self):
        again = study.analyze(synthetic.sensor_snapshot(
            {"uno-01": (lambda e: BASE_TEMP(e) + 1.5, lambda e: BASE_RH(e) * 0.9),
             "uno-002": (synthetic.diurnal(20.0, 6.0, shift_s=2 * 3600), lambda e: BASE_RH(e))}), _stations())[1]
        self.assertEqual(again, self.public)


class DewPointSeparationTest(unittest.TestCase):
    def test_indoor_style_heating_moves_temperature_and_rh_but_not_dew_point(self):
        def warm_rh(epoch):  # same moisture, air 3 degC warmer
            td = float(ag.dew_point(BASE_TEMP(epoch), BASE_RH(epoch)))
            warm = BASE_TEMP(epoch) + 3.0
            return 100 * np.exp(ag.MAGNUS_A * td / (ag.MAGNUS_B + td) - ag.MAGNUS_A * warm / (ag.MAGNUS_B + warm))

        snapshot = synthetic.sensor_snapshot({"uno-warm": (lambda e: BASE_TEMP(e) + 3.0, warm_rh)})
        public = study.analyze(snapshot, _stations(), devices=("uno-warm",))[1]
        self.assertAlmostEqual(_cell(public, "uno-warm", "temp_c")["bias"], 3.0, places=2)
        self.assertLess(_cell(public, "uno-warm", "rh_pct")["bias"], -8.0)
        self.assertLess(abs(_cell(public, "uno-warm", "dew_point_c")["bias"]), 0.05)


class GateTest(unittest.TestCase):
    def test_short_sensor_coverage_withholds_the_cell_not_the_run(self):
        first = station.local_epoch(study.FIRST_DAY, 0)
        sensors = {"uno-01": (BASE_TEMP, BASE_RH), "uno-002": (BASE_TEMP, BASE_RH)}
        snapshot = synthetic.sensor_snapshot(sensors, missing=lambda d, b: d == "uno-002" and b > first + 40 * 3600)
        public = study.analyze(snapshot, _stations())[1]
        thin = _cell(public, "uno-002", "temp_c")
        self.assertLess(thin["n"], ag.MIN_PAIRS)
        self.assertIn("withheld", thin)
        self.assertEqual(public["status"], "complete")
        self.assertEqual(public["primary_cells_released"], 3)

    def test_absent_device_is_withheld_and_all_absent_withholds_the_run(self):
        ask = study.DEVICES
        public = study.analyze(synthetic.sensor_snapshot({"uno-01": (BASE_TEMP, BASE_RH)}, requested=ask), _stations())[1]
        self.assertTrue(all("withheld" in c for c in public["cells"] if c["device"] == "uno-002"))
        empty = study.analyze(synthetic.sensor_snapshot({}, requested=ask), _stations())[1]
        self.assertEqual(empty["status"], "withheld")
        with self.assertRaises(ValueError):
            report.assert_publishable(empty)

    def test_failed_primary_station_makes_the_run_exploratory_and_unpublishable(self):
        snapshot = synthetic.sensor_snapshot({"uno-01": (BASE_TEMP, BASE_RH), "uno-002": (BASE_TEMP, BASE_RH)})
        public = study.analyze(snapshot, _stations(null_primary_from_hour=2))[1]  # 22 of 24 hours lost a day
        self.assertFalse(public["stations"]["466920"]["used"])
        self.assertEqual((public["status"], public["exploratory"]), ("withheld", True))
        spread = public["station_spread"]["temp_c"]  # the across-station spread does not need the primary station
        self.assertEqual(spread["across"]["n"], 168)
        self.assertIn("withheld", spread["versus_primary"]["C0AH10"])  # only 14 stamps overlap the failed primary
        self.assertFalse([c for c in public["cells"] if c["reference"] == "466920"])
        with self.assertRaises(ValueError):
            report.assert_publishable(public)

    def test_station_gap_below_the_gate_drops_only_from_pairing_not_from_the_spread(self):
        snapshot = synthetic.sensor_snapshot({"uno-01": (BASE_TEMP, BASE_RH), "uno-002": (BASE_TEMP, BASE_RH)})
        payloads = _stations()
        for payload in list(payloads["C0AH10"].values())[:2]:  # two flagged days of seven: 29% missing is too many
            for record in payload["data"][0]["dts"]:
                record["AirTemperature"]["Instantaneousf"] = 6
        public = study.analyze(snapshot, payloads)[1]
        self.assertFalse(public["stations"]["C0AH10"]["used"])
        self.assertAlmostEqual(public["stations"]["C0AH10"]["valid_temp_share"], 5 / 7, places=3)
        self.assertFalse([c for c in public["cells"] if c["reference"] == "C0AH10"])
        kept = public["station_spread"]["temp_c"]["versus_primary"]["C0AH10"]
        self.assertEqual(kept["n"], 168 - 48)  # still compared, over the stamps it has

    def test_a_station_just_above_the_gate_stays(self):
        snapshot = synthetic.sensor_snapshot({"uno-01": (BASE_TEMP, BASE_RH), "uno-002": (BASE_TEMP, BASE_RH)})
        payloads = _stations()
        for record in list(payloads["C0AH10"].values())[0]["data"][0]["dts"]:
            record["AirTemperature"]["Instantaneousf"] = 6
        public = study.analyze(snapshot, payloads)[1]
        self.assertTrue(public["stations"]["C0AH10"]["used"])
        self.assertAlmostEqual(public["stations"]["C0AH10"]["valid_temp_share"], 6 / 7, places=3)


class WindowsAndCalendarTest(unittest.TestCase):
    def test_burst_hours_are_dropped_only_in_s2(self):
        burst_day = station.local_epoch(date(2026, 12, 17), 0)
        snapshot = synthetic.sensor_snapshot(
            {"uno-01": (BASE_TEMP, BASE_RH), "uno-002": (BASE_TEMP, BASE_RH)},
            samples_per_bucket=lambda d, b: 5000 if d == "uno-01" and burst_day <= b < burst_day + 86400 else 60)
        public = study.analyze(snapshot, _stations())[1]
        primary, s2 = _cell(public, "uno-01", "temp_c"), _cell(public, "uno-01", "temp_c", window="s2")
        self.assertEqual(primary["n"], 168)
        self.assertGreaterEqual(public["devices"]["uno-01"]["burst_hours"], 24)
        self.assertLessEqual(s2["n"], 168 - 24)
        self.assertEqual(_cell(public, "uno-002", "temp_c", window="s2")["n"], 168)

    def test_burst_rule_counts_the_hourly_window_not_the_two_bucket_window(self):
        burst_day = station.local_epoch(date(2026, 12, 17), 0)
        snapshot = synthetic.sensor_snapshot(  # 100 per bucket: 200 in the primary window, 1200 in the hourly one
            {"uno-01": (BASE_TEMP, BASE_RH), "uno-002": (BASE_TEMP, BASE_RH)},
            samples_per_bucket=lambda d, b: 100 if d == "uno-01" and burst_day <= b < burst_day + 86400 else 60)
        public = study.analyze(snapshot, _stations())[1]
        # 720 + 40k samples in a window with k burst buckets passes 1080 from k = 10: the 23 stamps from 01:00 to 23:00
        self.assertEqual(public["devices"]["uno-01"]["burst_hours"], 23)
        self.assertEqual(_cell(public, "uno-01", "temp_c", window="s2")["n"], 168 - 23)

    def test_snapshot_that_does_not_match_the_protocol_is_an_input_error(self):
        good = synthetic.sensor_snapshot({"uno-01": (BASE_TEMP, BASE_RH), "uno-002": (BASE_TEMP, BASE_RH)})
        for broken in ({**good, "start_epoch": good["start_epoch"] + 300}, {**good, "end_epoch": good["end_epoch"] - 300},
                       {**good, "metrics": ["temp_c"]}, {**good, "devices": ["uno-01"]},
                       {**good, "rows": good["rows"] + [["uno-09", "temp_c", good["start_epoch"], 1.0, 1, 1]]}):
            with self.assertRaises(ValueError):
                study.analyze(broken, _stations())

    def test_snapshot_wider_than_the_protocol_window_is_accepted(self):
        sensors = {"uno-01": (BASE_TEMP, BASE_RH), "uno-002": (BASE_TEMP, BASE_RH)}
        good = synthetic.sensor_snapshot(sensors)
        wider = {**good, "start_epoch": good["start_epoch"] - 6 * 3600, "end_epoch": good["end_epoch"] + 6 * 3600}
        self.assertEqual(study.analyze(wider, _stations())[1], study.analyze(good, _stations())[1])

    def test_midnight_stamp_belongs_to_the_day_that_ended_and_to_the_night_band(self):
        stamps = [station.local_epoch(date(2026, 12, 20), 23), station.local_epoch(date(2026, 12, 21), 0),
                  station.local_epoch(date(2026, 12, 21), 1)]
        days, hours = study.day_ids(stamps), study.local_hours(stamps)
        self.assertEqual(days[0], days[1])
        self.assertEqual(days[2], days[1] + 1)
        self.assertEqual(list(hours), [23, 0, 1])
        night = next(b for b in ag.BANDS if b[0] == "night")
        self.assertTrue(ag.band_mask(hours, night[1], night[2]).all())  # 23:00, 00:00 and 01:00 are all night

    def test_stats_do_not_depend_on_input_order_of_station_days(self):
        payloads = _stations()
        shuffled = {sid: dict(reversed(list(days.items()))) for sid, days in copy.deepcopy(payloads).items()}
        snapshot = synthetic.sensor_snapshot({"uno-01": (BASE_TEMP, BASE_RH), "uno-002": (BASE_TEMP, BASE_RH)})
        self.assertEqual(study.analyze(snapshot, payloads)[1], study.analyze(snapshot, shuffled)[1])

    def test_median_needs_three_stations(self):
        a, b = np.array([1.0, np.nan]), np.array([3.0, np.nan])
        self.assertTrue(np.isnan(study._median_of([a, b])).all())
        self.assertEqual(study._median_of([a, b, np.array([2.0, 5.0])])[0], 2.0)


if __name__ == "__main__":
    unittest.main()
