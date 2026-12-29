"""Feasibility gate: thresholds, suppression and end-to-end run lifecycle on synthetic cohorts."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import pandas as pd

from rhr_common import runs
from rhr_common.garmin import clean_garmin


class CleaningRules(unittest.TestCase):
    def test_unknown_not_zero_for_invalid_values(self):
        frame = pd.DataFrame({
            "participant_id": ["a"] * 3, "calendardate": pd.date_range("2021-01-01", periods=3),
            "restingheartrateinbeatsperminute": [0, 55, -3], "steps": [-1, 0, 100],
            "averagestresslevel": [-1, 20, 30], "sleepdurationinseconds": [0, 3600, 7200]})
        result = clean_garmin(frame)
        self.assertTrue(result["rhr"].isna().tolist() == [True, False, True])
        self.assertEqual(result["steps"].isna().tolist(), [True, False, False])
        self.assertEqual(result["stress"].isna().tolist(), [True, False, False])
        self.assertEqual(result["sleep_hours"].isna().tolist(), [True, False, False])
        self.assertEqual(float(result.loc[2, "sleep_hours"]), 2.0)

    def test_duplicate_keys_rejected(self):
        frame = pd.DataFrame({"participant_id": ["a", "a"], "calendardate": ["2021-01-01"] * 2,
                              "restingheartrateinbeatsperminute": [55, 56], "steps": [1, 2],
                              "averagestresslevel": [1, 2], "sleepdurationinseconds": [1, 2]})
        with self.assertRaises(ValueError):
            clean_garmin(frame)


class PrivatePaths(unittest.TestCase):
    def test_runtime_rejects_escape_and_symlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / ".private"
            root.mkdir()
            outside = Path(tmp) / "outside"
            outside.mkdir()
            (root / "link").symlink_to(outside)
            with self.assertRaises(ValueError):
                runs.ensure_private(outside / "x", root)
            with self.assertRaises(ValueError):
                runs.ensure_private(root / "link" / "x", root)
            with self.assertRaises(ValueError):
                runs.new_run_directory("../escape", root)




class ManifestImmutability(unittest.TestCase):
    def test_start_and_terminal_records_cannot_be_overwritten(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / ".private"
            run_dir = runs.new_run_directory("m1", root)
            runs.start_run(run_dir, {"command": "x"}, Path(tmp))
            with self.assertRaises(FileExistsError):
                runs.start_run(run_dir, {"command": "x"}, Path(tmp))
            with self.assertRaises(ValueError):
                runs.finish_run(run_dir, "success", {})
            runs.finish_run(run_dir, "withheld", {"reason": "gate"})
            with self.assertRaises(FileExistsError):
                runs.finish_run(run_dir, "complete", {})


if __name__ == "__main__":
    unittest.main()
