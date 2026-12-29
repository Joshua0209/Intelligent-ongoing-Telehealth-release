"""Short windows on synthetic data: the baseline needs only the days there are, and Wave 12's windows are unchanged."""
from __future__ import annotations

import json
import tempfile
import unittest
from dataclasses import asdict, replace
from pathlib import Path

import numpy as np
import pandas as pd
from rhr_common import panels
from rhr_common.synthetic import cached_inputs
from rhr_distribution import export, study
from rhr_distribution.design import Settings

from rhr_distribution_short import panel, run

RHR = [60, 64, np.nan, 70, 66, 62, 80, 59, 61, 63, 65, np.nan, 67, 60, 58, 62, 64, 66, 68, 61, 63, 65, 59]


def one_person() -> pd.DataFrame:
    return pd.DataFrame({"participant_id": "a", "date": pd.date_range("2026-12-01", periods=len(RHR)), "rhr": RHR,
                         "steps": 5000.0, "sleep_hours": 7.0, "stress": 30.0})


class Baseline(unittest.TestCase):
    def test_baseline_is_the_median_of_the_days_there_are_up_to_the_window(self):
        frame = panels.rhr_panel(one_person(), baseline_days=7, min_baseline=1)
        values = np.array(RHR, dtype=float)
        for i, row in enumerate(frame.itertuples()):
            self.assertEqual(row.baseline, np.nanmedian(values[max(0, i - 6): i + 1]), i)
        self.assertEqual(frame["baseline"].iloc[0], 60)                    # a baseline on the first day
        self.assertEqual(frame["delta"].iloc[0], 4)                        # RHR of day 1 against it
        self.assertTrue(frame["dev1"].iloc[:1].isna().all())               # the lags that the history does not reach
        self.assertTrue(frame["dev_mean7"].iloc[:3].isna().all())          # and a thin history shows in dev_mean7

    def test_wave_12_windows_still_need_twenty_days(self):
        frame = panels.rhr_panel(one_person())
        self.assertTrue(frame["baseline"].iloc[:19].isna().all())          # fewer than 20 days with an RHR so far
        self.assertTrue(frame["baseline"].iloc[21:].notna().all())

    def test_a_behavior_anomaly_starts_after_the_minimum_number_of_prior_days(self):
        noisy = one_person().assign(steps=np.arange(1, len(RHR) + 1) * 100.0)
        frame = panels.behavior_features(noisy, pd.Timestamp("2026-12-31"), window=14, min_periods=3)
        known = frame.sort_values("date")["g_steps"].notna().to_numpy()
        self.assertEqual(list(np.flatnonzero(known)[:1]), [3])             # day 3 is the first with three days before it


class Panel(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.inputs = cached_inputs()
        cls.short_windows = study.windows_of(panel.short_settings())
        cls.default = panels.extended_panel(cls.inputs, splits=panels.SPLITS)
        cls.short = panels.extended_panel(cls.inputs, splits=panels.SPLITS, windows=cls.short_windows)

    def test_the_default_windows_are_still_the_wave_5_panel(self):
        panels.assert_wave5_equal(panels.extended_panel(self.inputs), self.inputs)
        pd.testing.assert_frame_equal(
            panels.extended_panel(self.inputs, splits=panels.SPLITS, windows=panels.DEFAULT_WINDOWS), self.default)

    def test_short_windows_give_more_origins_and_leave_the_environment_alone(self):
        self.assertGreater(len(self.short), len(self.default))
        fams = panels.families(self.short)
        for family in ("S", "G", "E", "Ep1092", "EO", "Gp", "V", "C", "X"):
            self.assertTrue(fams[family], family)
        keys = ["participant_id", "date"]
        both = self.short.merge(self.default[[*keys, *fams["E"]]], on=keys, suffixes=("", "_default"))
        self.assertGreater(len(both), len(self.default) * 0.9)
        for column in fams["E"][:5]:                                        # the station environment ignores the windows
            pd.testing.assert_series_equal(both[column], both[f"{column}_default"], check_names=False)
        self.assertFalse(self.short["baseline"].equals(self.default["baseline"].reindex(self.short.index)))

    def test_the_model_file_carries_the_windows_and_the_scales_of_the_short_behavior_window(self):
        sets = panels.feature_sets(self.short)
        columns = [*sets["S"], *sets["G"]]
        settings = replace(export.SYNTHETIC_SETTINGS, **panel.SHORT_WINDOWS)
        garmin = self.inputs.garmin
        artifact = export.build_artifact(study.prepare(self.short), columns, settings, garmin, panels.TRAIN_END,
                                         model_id="m", model_version="v", description="d")
        self.assertEqual(artifact["feature_params"]["spec"], panel.SHORT_WINDOWS)
        scales = artifact["feature_params"]["behavior_scales"]
        reference = export.feature_params(garmin, panels.TRAIN_END)["behavior_scales"]
        self.assertNotEqual(scales, reference)
        export.validate(artifact)


class RunGuards(unittest.TestCase):
    def completed_run(self, root: Path, run_id: str, settings) -> None:
        directory = root / "runs" / run_id
        directory.mkdir(parents=True, mode=0o700)
        (directory / "manifest.json").write_text(json.dumps({"status": "complete"}))
        (directory / "run.json").write_text(json.dumps({"settings": asdict(settings)}))

    def test_a_tune_or_evaluate_refuses_a_run_that_used_other_windows(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.completed_run(root, "gate-short", panel.short_settings())
            self.completed_run(root, "gate-long", Settings())
            run.require_same_windows("gate-short", panel.short_settings(), root)
            with self.assertRaisesRegex(ValueError, "feature windows"):
                run.require_same_windows("gate-long", panel.short_settings(), root)
            with self.assertRaisesRegex(ValueError, "feature windows"):
                run.require_same_windows("gate-short", Settings(), root)
            with self.assertRaisesRegex(ValueError, "feature windows"):
                run.execute("tune", "tune-x", root=root, gate_run="gate-long", check_inputs=False,
                            protocol=Path(tmp) / "unused.md")
            self.assertFalse((root / "runs" / "tune-x").exists())


if __name__ == "__main__":
    unittest.main()
