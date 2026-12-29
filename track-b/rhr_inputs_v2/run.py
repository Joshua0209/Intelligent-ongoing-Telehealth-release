"""Entry points: ``gate`` (counts only, nothing written but the gate report) and ``prepare`` (v2 inputs, exclusive).

Run from the directory that holds the experiment packages (the checkout root on Terra)::

    PYTHONPATH=. python -m rhr_inputs_v2.run gate --run-id gate-001
    PYTHONPATH=. python -m rhr_inputs_v2.run prepare --run-id v2-001

Restricted outputs go only to this module's ignored ``.private/`` tree and are created exclusively.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

from rhr_common import panels, prepare, runs
from rhr_common.air import AIR_YEARS
from rhr_common.panels import SPLITS

PACKAGE_DIR = Path(__file__).resolve().parent
PRIVATE_ROOT = PACKAGE_DIR / ".private"
TRACK_B = PACKAGE_DIR.parent
IMPORTED_MODULES = ("rhr_common",)
SEED = None  # no randomness anywhere in the preparation


def find_project(start: Path = PACKAGE_DIR) -> Path:
    for parent in [start, *start.parents]:
        if (parent / "IOT").is_dir():
            return parent
    raise FileNotFoundError("No IOT/ directory found above the experiment; pass --project")


def imported_hashes(track_b: Path = TRACK_B) -> dict:
    hashes = {}
    for module in IMPORTED_MODULES:
        for path in sorted((track_b / module).glob("*.py")):
            hashes[f"{module}/{path.name}"] = runs.sha256_file(path)
    return hashes


def source_file_hashes(project: Path, mapping_path: Path, garmin_v1: Path, air_v1: Path) -> dict:
    sources = [project / prepare.GARMIN_SOURCE, project / prepare.WIDE_SOURCE,
               *[project / prepare.AIR_DIR / f"daily_long_{y}_geo.parquet" for y in AIR_YEARS]]
    hashes = {str(p.relative_to(project)): runs.sha256_file(p) for p in sources}
    hashes["mapping.csv"] = runs.sha256_file(mapping_path)
    hashes["garmin_daily.csv (v1)"] = runs.sha256_file(garmin_v1)
    hashes["air_daily.csv (v1)"] = runs.sha256_file(air_v1)
    hashes["calendar_tw.json"] = runs.sha256_file(panels.CALENDAR_PATH)
    return hashes


def new_inputs_directory(run_id: str, root: Path = PRIVATE_ROOT) -> Path:
    """Exclusively create ``<root>/inputs/<run_id>``."""
    os.umask(0o077)
    parent = runs.ensure_private(Path(root) / "inputs", root)
    parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(parent, 0o700)
    destination = runs.ensure_private(parent / run_id, root)
    if not runs._RUN_ID.fullmatch(run_id):
        raise ValueError("run_id must be a short file-safe token")
    destination.mkdir(mode=0o700)
    return destination


def run_gate(sources: dict, run_id: str, hashes: dict, v1: tuple, root: Path = PRIVATE_ROOT) -> Path:
    """Counts-only gate: build in memory, check v1 equality and Wave 5 equality, write ``gate.json`` only."""
    run_dir = runs.new_run_directory(run_id, root)
    started = time.time()
    runs.start_run(run_dir, {"command": "gate", "input_sha256": hashes, "imported_source_sha256": imported_hashes(),
                             "split_dates": SPLITS, "seed": SEED}, PACKAGE_DIR)
    try:
        inputs, prep = prepare.build_inputs(sources)
        equality = prepare.v1_equality(inputs.garmin_v2, inputs.air_v2, *v1)
        report, _ = prepare.gate_counts(inputs, prep["linkage"])
        report = {"v1_equality": equality, "air_notes": prep["air"], **prepare.table_audit(inputs), **report}
        runs.write_private_json(run_dir, "gate.json", report, root)
        verdict = all(entry["match"] for entry in report["key_counts"].values())
        runs.finish_run(run_dir, "complete", {"seconds": round(time.time() - started, 1), "key_counts_match": verdict})
    except Exception as error:  # record the type only; messages can carry restricted values
        runs.finish_run(run_dir, "failed", {"exception_type": type(error).__name__})
        raise
    return run_dir


def run_prepare(sources: dict, run_id: str, hashes: dict, v1_paths: tuple[Path, Path], mapping_path: Path,
                root: Path = PRIVATE_ROOT) -> Path:
    """Write ``garmin_daily_v2.csv``, ``air_daily_v2.csv``, ``static_v2.csv``, ``audit.json`` and the manifest."""
    out = new_inputs_directory(run_id, root)
    started = time.time()
    runs.start_run(out, {"command": "prepare", "input_sha256": hashes, "imported_source_sha256": imported_hashes(),
                         "split_dates": SPLITS, "seed": SEED}, PACKAGE_DIR)
    try:
        inputs, prep = prepare.build_inputs(sources)
        equality = prepare.v1_equality(inputs.garmin_v2, inputs.air_v2, *prepare.read_v1_tables(*v1_paths))
        names = {"garmin_daily_v2.csv": inputs.garmin_v2, "air_daily_v2.csv": inputs.air_v2,
                 "static_v2.csv": inputs.static}
        for name, frame in names.items():
            prepare.write_csv_exclusive(frame, runs.ensure_private(out / name, root))
        reloaded = panels.load_inputs(out, mapping_path)
        wave5 = prepare.wave5_reference_equal(out, mapping_path, *v1_paths)
        gate, _ = prepare.gate_counts(reloaded, prep["linkage"])
        audit = {"v1_equality": equality, "wave5_panel_equality": wave5, "air_notes": prep["air"],
                 **prepare.table_audit(reloaded), **gate}
        runs.write_private_json(out, "audit.json", audit, root)
        runs.finish_run(out, "complete", {
            "seconds": round(time.time() - started, 1),
            "output_sha256": {name: runs.sha256_file(out / name) for name in names},
            "mapping": {"path": str(mapping_path.name), "sha256": hashes["mapping.csv"]},
            "key_counts_match": all(entry["match"] for entry in gate["key_counts"].values())})
    except Exception as error:  # record the type only; messages can carry restricted values
        runs.finish_run(out, "failed", {"exception_type": type(error).__name__})
        raise
    return out


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("gate", "prepare"):
        item = sub.add_parser(name)
        item.add_argument("--run-id", required=True)
        item.add_argument("--project", type=Path, default=None)
        item.add_argument("--mapping", type=Path, default=panels.DEFAULT_MAPPING)
        item.add_argument("--garmin-v1", type=Path, default=prepare.GARMIN_V1)
        item.add_argument("--air-v1", type=Path, default=prepare.AIR_V1)
    args = parser.parse_args(argv)
    os.umask(0o077)
    project = (args.project or find_project()).resolve()
    hashes = source_file_hashes(project, args.mapping, args.garmin_v1, args.air_v1)
    sources = prepare.read_sources(project, args.mapping)
    if args.command == "gate":
        run_dir = run_gate(sources, args.run_id, hashes, prepare.read_v1_tables(args.garmin_v1, args.air_v1))
    else:
        run_dir = run_prepare(sources, args.run_id, hashes, (args.garmin_v1, args.air_v1), args.mapping)
    manifest = json.loads((run_dir / "manifest.json").read_text())
    print(json.dumps({"run_dir": str(run_dir.relative_to(PACKAGE_DIR)), "status": manifest["status"]}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
