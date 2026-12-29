"""Entry points of Wave 12: ``gate`` (counts only), ``tune`` (validation only) and ``evaluate``.

Run from the directory that holds the experiment packages (Terra: the checkout root)::

    PYTHONPATH=. python -m rhr_distribution.run gate --run-id gate-001
    PYTHONPATH=. python -m rhr_distribution.run tune --run-id tune-001 --gate-run gate-001
    PYTHONPATH=. python -m rhr_distribution.run evaluate --run-id eval-001 --tune-run tune-001

``tune`` and ``evaluate`` refuse to run unless ``PROTOCOL.md`` is frozen. Each command runs once in an exclusively
created private run directory (``run.json`` at start, ``manifest.json`` at the end).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from dataclasses import asdict
from pathlib import Path

import numpy as np
from rhr_common import runs
from rhr_common.runs import clean, require_complete_inputs, versions

from . import design, study
from .design import Settings

PACKAGE_DIR = Path(__file__).resolve().parent
PRIVATE_ROOT = PACKAGE_DIR / ".private"
TRACK_B = PACKAGE_DIR.parent
PROTOCOL = PACKAGE_DIR / "PROTOCOL.md"
DEFAULT_INPUTS = TRACK_B / "rhr_inputs_v2/.private/inputs/v2-001"
COMMANDS = ("gate", "tune", "evaluate")
IMPORTED = ("rhr_common",)
FROZEN = re.compile(r"\*\*Status\*\*:\s*\*\*Frozen\b")


class ProtocolNotFrozen(RuntimeError):
    """``tune`` and ``evaluate`` need a frozen protocol."""


def require_frozen(protocol: Path = PROTOCOL) -> None:
    head = "\n".join(Path(protocol).read_text(encoding="utf-8").splitlines()[:6])
    if not FROZEN.search(head):
        raise ProtocolNotFrozen("PROTOCOL.md is not frozen; only `gate` may run")


def imported_sources(modules: tuple = IMPORTED) -> dict:
    out = {}
    for module in modules:
        directory = TRACK_B / module
        if directory.is_dir():
            for path in sorted(directory.glob("*.py")):
                out[f"{module}/{path.name}"] = runs.sha256_file(path)
    return out


def _hashes(directory: Path) -> dict:
    return {p.name: runs.sha256_file(p) for p in sorted(Path(directory).iterdir()) if p.is_file()}


def _read_json(path: Path):
    return json.loads(Path(path).read_text())


def _completed_run(run_id: str, root: Path) -> Path:
    directory = runs.ensure_private(Path(root) / "runs" / run_id, root)
    if _read_json(directory / "manifest.json").get("status") != "complete":
        raise RuntimeError(f"run {run_id} is not complete")
    return directory


def _write_arrays(run_dir: Path, name: str, arrays: dict, root: Path) -> Path:
    target = runs.ensure_private(Path(run_dir) / name, root)
    with open(target, "xb") as stream:                    # exclusive: never overwrites
        np.savez_compressed(stream, **arrays)
    return target


def execute(command: str, run_id: str, *, inputs_dir: Path = DEFAULT_INPUTS, root: Path = PRIVATE_ROOT,
            loader=study.load_inputs_panel, settings: Settings | None = None, gate_run: str | None = None,
            tune_run: str | None = None, check_inputs: bool = True, protocol: Path = PROTOCOL,
            package_dir: Path = PACKAGE_DIR, imported: tuple = IMPORTED) -> Path:
    """Run one command in a new private run directory; the manifest records complete / failed. ``package_dir`` is the
    experiment whose sources the run records (another experiment that reuses this one passes its own and lists this
    one in ``imported``)."""
    if command not in COMMANDS:
        raise ValueError(f"unknown command {command}")
    os.umask(0o077)
    settings = settings or Settings()
    if command != "gate":
        require_frozen(protocol)
    details = {"command": command, "seed": settings.seed, "splits": design.SPLITS, "settings": asdict(settings),
               "imported_sources": imported_sources(imported), "extra_versions": versions(),
               "protocol_sha256": runs.sha256_file(protocol) if Path(protocol).exists() else None}
    references = {}
    if command == "tune":
        if gate_run is None:
            raise ValueError("tune needs --gate-run")
        references["diagnostics.json"] = _completed_run(gate_run, root) / "diagnostics.json"
        details["gate_run"] = gate_run
    if command == "evaluate":
        if tune_run is None:
            raise ValueError("evaluate needs --tune-run")
        references["tune.json"] = _completed_run(tune_run, root) / "tune.json"
        details["tune_run"] = tune_run
    if check_inputs:
        details["inputs_manifest"] = require_complete_inputs(inputs_dir)
    details["input_sha256"] = _hashes(inputs_dir) if Path(inputs_dir).is_dir() else {}
    details["reference_sha256"] = {name: runs.sha256_file(path) for name, path in references.items()}
    run_dir = runs.new_run_directory(run_id, root)
    started = time.time()
    runs.start_run(run_dir, details, package_dir)
    try:
        loaded = loader(inputs_dir)
        if command == "gate":
            runs.write_private_json(run_dir, "diagnostics.json", clean(study.diagnostics(loaded, settings)), root)
        elif command == "tune":
            gate = _read_json(references["diagnostics.json"])
            record = study.tune(loaded, settings, gate["retained_thresholds"], gate["retained_event_thresholds"])
            runs.write_private_json(run_dir, "tune.json", clean(record), root)
        else:
            record = _read_json(references["tune.json"])
            report, arrays = study.evaluate_run(loaded, settings, record)
            _write_arrays(run_dir, "distributions.npz", arrays, root)
            runs.write_private_json(run_dir, "evaluation.json", clean(report), root)
        runs.finish_run(run_dir, "complete", {"seconds": round(time.time() - started, 1)})
    except Exception as error:  # record the type only; messages can carry restricted values
        runs.finish_run(run_dir, "failed", {"exception_type": type(error).__name__})
        raise
    return run_dir


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in COMMANDS:
        item = sub.add_parser(name)
        item.add_argument("--run-id", required=True)
        item.add_argument("--inputs", type=Path, default=DEFAULT_INPUTS)
        item.add_argument("--features", choices=sorted(design.FEATURE_SETS), default="primary",
                          help="'F4' is the descriptive sensitivity feature set; use fresh run ids for it")
        if name == "tune":
            item.add_argument("--gate-run", default="gate-001")
        if name == "evaluate":
            item.add_argument("--tune-run", default="tune-001")
    args = parser.parse_args(argv)
    run_dir = execute(args.command, args.run_id, inputs_dir=args.inputs, gate_run=getattr(args, "gate_run", None),
                      tune_run=getattr(args, "tune_run", None), settings=Settings(features=args.features))
    manifest = _read_json(run_dir / "manifest.json")
    print(json.dumps({"run_dir": str(run_dir.relative_to(PACKAGE_DIR)), "status": manifest["status"]}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
