"""Run lifecycle of ``prepare``: exclusive private outputs, the manifest, and a failed run that keeps the type only."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from rhr_common import panels, prepare, runs, static, synthetic

from rhr_inputs_v2 import run


class Lifecycle(unittest.TestCase):
    def test_prepare_run_writes_exclusive_inputs_inside_private_and_manifest(self):
        sources = synthetic.make_raw_sources(0)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / ".private"
            root.mkdir()
            mapping = Path(tmp) / "mapping.csv"
            sources["mapping"].to_csv(mapping, index=False)
            inputs, _ = prepare.build_inputs(sources)
            v1 = (Path(tmp) / "garmin_daily.csv", Path(tmp) / "air_daily.csv")
            inputs.garmin.to_csv(v1[0], index=False)
            inputs.air.to_csv(v1[1], index=False)
            hashes = {"mapping.csv": runs.sha256_file(mapping)}
            out = run.run_prepare(sources, "v2-test", hashes, v1, mapping, root)
            self.assertEqual(out.parent, (root / "inputs").resolve())
            manifest = json.loads((out / "manifest.json").read_text())
            self.assertEqual(manifest["status"], "complete")
            self.assertEqual(set(manifest["output_sha256"]), {"garmin_daily_v2.csv", "air_daily_v2.csv", "static_v2.csv"})
            audit = json.loads((out / "audit.json").read_text())
            self.assertEqual(audit["v1_equality"]["garmin"]["cell_mismatches"], 0)
            self.assertEqual(audit["wave5_panel_equality"]["keys_equal"], True)
            for name in ("run.json", "manifest.json", "audit.json", "static_v2.csv"):
                self.assertEqual((out / name).stat().st_mode & 0o077, 0)
            reloaded = panels.load_inputs(out, mapping)
            self.assertEqual(list(reloaded.static.columns), static.encoded_columns())
            with self.assertRaises(FileExistsError):                          # an existing run is never reused
                run.run_prepare(sources, "v2-test", hashes, v1, mapping, root)
            with self.assertRaises(ValueError):                               # output must stay inside .private
                run.new_inputs_directory("../escape", root)

    def test_failed_prepare_records_exception_type_only(self):
        sources = synthetic.make_raw_sources(0)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / ".private"
            root.mkdir()
            garmin = Path(tmp) / "garmin_daily.csv"
            inputs, _ = prepare.build_inputs(sources)
            inputs.garmin.assign(rhr=inputs.garmin["rhr"] + 1.0).to_csv(garmin, index=False)   # a v1 file that differs
            air = Path(tmp) / "air_daily.csv"
            inputs.air.to_csv(air, index=False)
            with self.assertRaises(prepare.V1Mismatch):
                run.run_prepare(sources, "v2-bad", {"mapping.csv": "x"}, (garmin, air), Path(tmp) / "m.csv", root)
            manifest = json.loads((root / "inputs" / "v2-bad" / "manifest.json").read_text())
            self.assertEqual(manifest["status"], "failed")
            self.assertEqual(manifest["exception_type"], "V1Mismatch")
            self.assertFalse((root / "inputs" / "v2-bad" / "garmin_daily_v2.csv").exists())


if __name__ == "__main__":
    unittest.main()
