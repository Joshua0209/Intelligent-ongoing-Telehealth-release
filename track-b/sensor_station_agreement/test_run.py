"""Run lifecycle on synthetic data in a temporary private root: provenance, immutability and release."""
import json
import tempfile
import unittest
from pathlib import Path

from rhr_common import runs

from . import report, run, station, study, synthetic

BASE_TEMP = synthetic.diurnal(20.0, 6.0)
BASE_RH = synthetic.diurnal(65.0, -12.0)


def _fake_fetch(station_id, day):
    return synthetic.codis_payload(station_id, day, lambda e: BASE_TEMP(e) + (0.2 if station_id != "466920" else 0.0),
                                   lambda e: BASE_RH(e))


class FakeConnection:
    def __init__(self, rows):
        self.rows = rows

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def cursor(self):
        rows = self.rows

        class Cursor:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def execute(self, query, params):
                pass

            def fetchall(self):
                return rows
        return Cursor()


class PipelineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / ".private"
        self.reports = Path(self.tmp.name) / "reports"
        snapshot = synthetic.sensor_snapshot({"uno-01": (lambda e: BASE_TEMP(e) + 1.0, BASE_RH),
                                              "uno-002": (lambda e: BASE_TEMP(e) - 1.0, BASE_RH)})
        run.fetch_sensor("sensor-1", ["uno-01", "uno-002"], lambda: FakeConnection(snapshot["rows"]), self.root)
        run.fetch_station("station-1", _fake_fetch, self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def _manifest(self, run_id):
        return json.loads((self.root / "runs" / run_id / "manifest.json").read_text())

    def test_fetch_runs_record_hashes_and_restrict_permissions(self):
        sensor_manifest, station_manifest = self._manifest("sensor-1"), self._manifest("station-1")
        self.assertEqual((sensor_manifest["status"], station_manifest["status"]), ("complete", "complete"))
        self.assertEqual(station_manifest["files"], 5 * 7)
        self.assertEqual(sensor_manifest["output_sha256"]["sensor_5m.json"],
                         runs.sha256_file(self.root / "runs/sensor-1/sensor_5m.json"))
        mode = (self.root / "runs/sensor-1/sensor_5m.json").stat().st_mode & 0o777
        self.assertEqual(mode, 0o600)
        self.assertEqual((self.root / "runs/sensor-1").stat().st_mode & 0o777, 0o700)

    def test_analyze_publish_round_trip(self):
        run.analyze("analysis-1", "sensor-1", "station-1", self.root)
        manifest = self._manifest("analysis-1")
        self.assertEqual((manifest["status"], manifest["primary_cells_released"]), ("complete", 6))
        started = json.loads((self.root / "runs/analysis-1/run.json").read_text())
        self.assertIn("PROTOCOL.md", started["source_sha256"])
        self.assertEqual(len(started["input_sha256"]), 1 + 5 * 7)
        run.publish("analysis-1", self.root, self.reports)
        summary = json.loads((self.reports / "summary.json").read_text())
        self.assertEqual(summary["status"], "complete")
        self.assertIn("## 主要結果", (self.reports / "REPORT.md").read_text())
        with self.assertRaises(FileExistsError):
            run.publish("analysis-1", self.root, self.reports)

    def test_run_ids_are_never_reused_and_must_be_file_safe(self):
        with self.assertRaises(FileExistsError):
            run.fetch_station("station-1", _fake_fetch, self.root)
        with self.assertRaises(ValueError):
            run.fetch_station("../escape", _fake_fetch, self.root)

    def test_analyze_refuses_an_input_changed_after_it_was_fetched(self):
        target = self.root / "runs/station-1/station" / f"466920_{study.FIRST_DAY.isoformat()}.json"
        target.write_text(target.read_text().replace("20", "21", 1))
        with self.assertRaises(ValueError):
            run.analyze("analysis-2", "sensor-1", "station-1", self.root)
        self.assertFalse((self.root / "runs/analysis-2").exists())

    def test_failed_run_keeps_the_exception_type_only(self):
        def broken(station_id, day):
            raise ConnectionError("secret-host.example refused")

        with self.assertRaises(ConnectionError):
            run.fetch_station("station-bad", broken, self.root)
        manifest = self._manifest("station-bad")
        self.assertEqual((manifest["status"], manifest["exception_type"]), ("failed", "ConnectionError"))
        self.assertNotIn("secret-host", json.dumps(manifest))

    def test_malformed_station_response_fails_the_fetch_and_is_not_saved(self):
        def short(station_id, day):
            payload = _fake_fetch(station_id, day)
            payload["data"][0]["dts"].pop()
            return payload

        with self.assertRaises(ValueError):
            run.fetch_station("station-short", short, self.root)
        self.assertEqual(self._manifest("station-short")["status"], "failed")
        self.assertFalse(list((self.root / "runs/station-short/station").glob("*.json")))

    def test_interrupt_still_leaves_a_failed_manifest(self):
        def interrupted(station_id, day):
            raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            run.fetch_station("station-int", interrupted, self.root)
        self.assertEqual(self._manifest("station-int")["exception_type"], "KeyboardInterrupt")

    def test_inputs_of_the_wrong_kind_are_refused_before_a_run_directory_exists(self):
        with self.assertRaises(ValueError):
            run.analyze("analysis-swap", "station-1", "sensor-1", self.root)
        self.assertFalse((self.root / "runs/analysis-swap").exists())

    def test_sensor_snapshot_for_fewer_devices_fails_the_run_instead_of_withholding(self):
        snapshot = synthetic.sensor_snapshot({"uno-01": (BASE_TEMP, BASE_RH)})
        run.fetch_sensor("sensor-one", ["uno-01"], lambda: FakeConnection(snapshot["rows"]), self.root)
        with self.assertRaises(ValueError):
            run.analyze("analysis-one", "sensor-one", "station-1", self.root)
        self.assertEqual(self._manifest("analysis-one")["status"], "failed")

    def test_start_marker_pins_the_shared_runtime_module(self):
        started = json.loads((self.root / "runs/sensor-1/run.json").read_text())
        self.assertEqual(started["runtime_sha256"], runs.sha256_file(Path(runs.__file__)))

    def test_missing_password_stops_before_any_run_is_created(self):
        import contextlib
        import io
        from unittest import mock

        with mock.patch.dict("os.environ", {}, clear=False) as env, contextlib.redirect_stderr(io.StringIO()) as err:
            env.pop("TELEHEALTH_READER_PASSWORD", None)
            with self.assertRaises(SystemExit):
                run.main(["fetch-sensor", "--run-id", "sensor-nopw"])
        self.assertIn("TELEHEALTH_READER_PASSWORD", err.getvalue())
        self.assertFalse((run.PRIVATE_ROOT / "runs/sensor-nopw").exists())

    def test_publish_refuses_a_summary_edited_after_the_run(self):
        run.analyze("analysis-4", "sensor-1", "station-1", self.root)
        path = self.root / "runs/analysis-4/public_summary.json"
        path.write_text(path.read_text().replace('"complete"', '"complete" ', 1))
        with self.assertRaises(ValueError):
            run.publish("analysis-4", self.root, self.reports)
        self.assertFalse(self.reports.exists())

    def test_publish_does_not_leave_half_a_release(self):
        run.analyze("analysis-5", "sensor-1", "station-1", self.root)
        self.reports.mkdir()
        (self.reports / "REPORT.md").write_text("earlier release")
        with self.assertRaises(FileExistsError):
            run.publish("analysis-5", self.root, self.reports)
        self.assertEqual(sorted(p.name for p in self.reports.iterdir()), ["REPORT.md"])

    def test_release_check_enforces_every_gate_again(self):
        _, public = study.analyze(synthetic.sensor_snapshot({"uno-01": (BASE_TEMP, BASE_RH)}),
                                  {sid: {d: _fake_fetch(sid, d) for d in station.report_days(study.FIRST_DAY, study.LAST_DAY)}
                                   for sid in station.STATIONS}, devices=("uno-01",))
        released = next(c for c in public["cells"] if c["primary"] and c["variable"] == "temp_c")

        def tampered(edit):
            copy = json.loads(json.dumps(public))
            edit(next(c for c in copy["cells"] if c["primary"] and c["variable"] == "temp_c"), copy)
            return copy

        cases = {
            "pair gate": lambda c, s: c.update(n=47),
            "band gate": lambda c, s: c["bands"]["night"].update(n=11),
            "interval on two days": lambda c, s: c["ci"].update(days=2),
            "daily range on two days": lambda c, s: c["daily_range"].update(days=2),
            "foreign cell key": lambda c, s: c.update(hourly_sensor=[1.0]),
            "epoch integer": lambda c, s: c.update(median_diff=1_700_000_000),
            "array": lambda c, s: c["ci"].update(bias=[1.0, 2.0, 3.0]),
            "spread gate": lambda c, s: s["station_spread"]["temp_c"]["across"].update(n=47),
        }
        self.assertEqual(released["n"], 168)
        for name, edit in cases.items():
            with self.subTest(name), self.assertRaises(ValueError):
                report.assert_publishable(tampered(edit))

    def test_release_check_rejects_timestamps_and_foreign_keys(self):
        _, public = study.analyze(synthetic.sensor_snapshot({"uno-01": (BASE_TEMP, BASE_RH)}),
                                  {sid: {d: _fake_fetch(sid, d) for d in station.report_days(study.FIRST_DAY, study.LAST_DAY)}
                                   for sid in station.STATIONS}, devices=("uno-01",))
        report.assert_publishable(public)
        for tampered in ({**public, "hourly": [1, 2]}, {**public, "window": {**public["window"], "first_day": "2026-12-14T01:00"}}):
            with self.assertRaises(ValueError):
                report.assert_publishable(tampered)


if __name__ == "__main__":
    unittest.main()
