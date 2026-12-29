"""Input validation: CODiS responses and sensor snapshots are rejected rather than silently repaired."""
import copy
import unittest
from datetime import date

import numpy as np

from . import sensor, station, study, synthetic

DAY = date(2026, 12, 14)


def _payload(**kwargs):
    return synthetic.codis_payload("466920", DAY, lambda e: 20.0, lambda e: 70.0, **kwargs)


class StationParseTest(unittest.TestCase):
    def test_midnight_label_moves_to_the_next_day_and_grid_is_exact(self):
        rows = station.parse_report_day(_payload(), "466920", DAY)
        self.assertEqual(sorted(rows), [station.local_epoch(DAY, h) for h in range(1, 25)])
        self.assertEqual(rows[station.local_epoch(DAY, 24)], {"temp_c": 20.0, "rh_pct": 70.0})

    def test_quality_flagged_and_null_values_are_missing_not_zero(self):
        payload = _payload(flagged_hours=(3,))
        payload["data"][0]["dts"][4]["RelativeHumidity"]["Instantaneous"] = None
        rows = station.parse_report_day(payload, "466920", DAY)
        self.assertIsNone(rows[station.local_epoch(DAY, 3)]["temp_c"])
        self.assertIsNone(rows[station.local_epoch(DAY, 5)]["rh_pct"])
        self.assertEqual(rows[station.local_epoch(DAY, 4)]["temp_c"], 20.0)

    def test_malformed_responses_fail(self):
        base = _payload()
        for mutate in (lambda p: p.update(code=500), lambda p: p["metadata"].update(timezone="+00:00"),
                       lambda p: p.update(data=[]), lambda p: p["data"][0].update(StationID="C0AH10"),
                       lambda p: p["data"][0]["dts"].pop(), lambda p: p["data"][0]["dts"].append(p["data"][0]["dts"][0])):
            broken = copy.deepcopy(base)
            mutate(broken)
            with self.assertRaises(ValueError):
                station.parse_report_day(broken, "466920", DAY)

    def test_duplicate_stamp_is_rejected(self):
        broken = _payload()
        broken["data"][0]["dts"][1]["DataTime"] = broken["data"][0]["dts"][0]["DataTime"]
        with self.assertRaises(ValueError):
            station.parse_report_day(broken, "466920", DAY)

    def test_foreign_utc_offset_in_a_record_is_rejected(self):
        broken = _payload()
        broken["data"][0]["dts"][0]["DataTime"] = f"{DAY.isoformat()}T01:00:00+00:00"
        with self.assertRaises(ValueError):
            station.parse_report_day(broken, "466920", DAY)
        broken["data"][0]["dts"][0]["DataTime"] = f"{DAY.isoformat()}T01:00:00+08:00"
        self.assertEqual(len(station.parse_report_day(broken, "466920", DAY)), 24)

    def test_fetch_refuses_redirects_and_oversized_responses(self):
        from unittest import mock

        self.assertIsNone(station._NoRedirect().redirect_request(None, None, 302, "Found", {}, "http://elsewhere.example/"))

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self, limit):
                return b"x" * limit

        class Opener:
            def open(self, request, timeout):
                return Response()

        with mock.patch("urllib.request.build_opener", return_value=Opener()), mock.patch("time.sleep"):
            with self.assertRaises(ValueError):
                station.fetch_report_day("466920", DAY)

    def test_series_must_cover_the_whole_window(self):
        grid = station.stamp_grid(study.FIRST_DAY, study.LAST_DAY)
        days = {d: synthetic.codis_payload("466920", d, lambda e: 1.0, lambda e: 50.0)
                for d in station.report_days(study.FIRST_DAY, study.LAST_DAY)}
        arrays = station.station_arrays(days, "466920", grid)
        self.assertEqual(arrays["temp_c"].shape, (168,))
        days.pop(study.LAST_DAY)
        with self.assertRaises(ValueError):
            station.station_arrays(days, "466920", grid)

    def test_grid_is_168_contiguous_hours(self):
        grid = station.stamp_grid(study.FIRST_DAY, study.LAST_DAY)
        self.assertEqual(len(grid), 168)
        self.assertEqual(set(np.diff(grid)), {3600})


class WindowTest(unittest.TestCase):
    def _buckets(self, starts, n=60):
        return {s: (20.0 * n, n, n) for s in starts}

    def test_primary_needs_both_buckets_and_enough_samples(self):
        stamp = 1_000_000 * 300
        both = self._buckets([stamp - 300, stamp])
        self.assertEqual(sensor.window_value(both, stamp, sensor.PRIMARY)[0], 20.0)
        self.assertIsNone(sensor.window_value(self._buckets([stamp]), stamp, sensor.PRIMARY)[0])
        self.assertIsNone(sensor.window_value(self._buckets([stamp - 300, stamp], n=10), stamp, sensor.PRIMARY)[0])

    def test_hourly_window_tolerates_three_missing_buckets_but_not_four(self):
        stamp = 1_000_000 * 300
        starts = [stamp - 1800 + 300 * k for k in range(12)]
        self.assertEqual(sensor.window_value(self._buckets(starts[3:]), stamp, sensor.HOURLY)[0], 20.0)
        self.assertIsNone(sensor.window_value(self._buckets(starts[4:]), stamp, sensor.HOURLY)[0])

    def test_hourly_window_also_needs_enough_samples(self):
        stamp = 1_000_000 * 300
        starts = [stamp - 1800 + 300 * k for k in range(12)]
        self.assertIsNone(sensor.window_value(self._buckets(starts[:9], n=15), stamp, sensor.HOURLY)[0])  # 135 < 144
        self.assertIsNotNone(sensor.window_value(self._buckets(starts[:9], n=16), stamp, sensor.HOURLY)[0])  # 144

    def test_value_is_sample_weighted_and_total_counts_every_bucket(self):
        stamp = 1_000_000 * 300
        buckets = {stamp - 300: (10.0 * 30, 30, 30), stamp: (20.0 * 90, 90, 5000)}
        value, total = sensor.window_value(buckets, stamp, sensor.PRIMARY)
        self.assertAlmostEqual(value, (10 * 30 + 20 * 90) / 120)
        self.assertEqual(total, 5030)

    def test_snapshot_loader_rejects_bad_layouts(self):
        good = sensor.snapshot_payload([["uno-01", "temp_c", 600, 1.0, 1, 1]], ["uno-01"], 0, 1)
        self.assertIn(600, sensor.load_buckets(good)["uno-01"]["temp_c"])
        for rows in ([["uno-01", "light_raw", 600, 1.0, 1, 1]], [["uno-01", "temp_c", 601, 1.0, 1, 1]],
                     [["uno-01", "temp_c", 600, 1.0, 1, 1]] * 2):
            with self.assertRaises(ValueError):
                sensor.load_buckets(sensor.snapshot_payload(rows, ["uno-01"], 0, 1))
        with self.assertRaises(ValueError):
            sensor.load_buckets({**good, "columns": ["x"]})


class FetchRowsTest(unittest.TestCase):
    def test_only_the_two_metrics_of_the_five_minute_table_are_requested(self):
        from decimal import Decimal

        seen = {}

        class Cursor:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def execute(self, query, params):
                seen["query"], seen["params"] = query, params

            def fetchall(self):
                return [("uno-01", "temp_c", 600, Decimal("21.5"), Decimal(3), Decimal(3))]

        class Connection:
            def cursor(self):
                return Cursor()

        rows = sensor.fetch_rows(Connection(), ["uno-01"], 0, 1000)
        self.assertEqual(rows, [["uno-01", "temp_c", 600, 21.5, 3, 3]])
        self.assertEqual(seen["params"], (["uno-01"], ["temp_c", "rh_pct"], 0, 1000))
        self.assertIn("FROM insight_pi_5m", seen["query"])
        self.assertTrue(seen["query"].strip().upper().startswith("SELECT"))


if __name__ == "__main__":
    unittest.main()
