"""Entry points of Wave 14: ``gate`` (counts and key check), ``tune`` (validation only) and ``evaluate``.

Run from the directory that holds the experiment packages (Terra: the checkout root); the Wave 12 runs this experiment is
paired with are read from ``rhr_distribution/.private/runs``::

    PYTHONPATH=. python -m rhr_distribution_env.run gate --run-id gate-002 --ref-gate gate-001 --ref-eval eval-001
    PYTHONPATH=. python -m rhr_distribution_env.run tune --run-id tune-001 --gate-run gate-002 \\
        --ref-tune tune-001 --ref-tune-f4 tune-f4-001
    PYTHONPATH=. python -m rhr_distribution_env.run evaluate --run-id eval-001 --tune-run tune-001

``tune`` and ``evaluate`` refuse to run unless ``PROTOCOL.md`` is frozen. Each command runs once in an exclusively created
private run directory (``run.json`` at start, ``manifest.json`` at the end).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from dataclasses import asdict
from pathlib import Path

import numpy as np
from rhr_common import runs
from rhr_common.runs import clean, require_complete_inputs, versions
from rhr_distribution import run as wave12_run
from rhr_distribution.run import FROZEN, ProtocolNotFrozen, require_frozen  # noqa: F401

from . import design, study
from .design import Settings

PACKAGE_DIR = Path(__file__).resolve().parent
PRIVATE_ROOT = PACKAGE_DIR / ".private"
TRACK_B = PACKAGE_DIR.parent
PROTOCOL = PACKAGE_DIR / "PROTOCOL.md"
WAVE12_ROOT = wave12_run.PRIVATE_ROOT
DEFAULT_INPUTS = wave12_run.DEFAULT_INPUTS
COMMANDS = ("gate", "tune", "evaluate")
IMPORTED = ("rhr_common", "rhr_distribution")


def imported_sources(modules: tuple = IMPORTED) -> dict:
    out = {}
    for module in modules:
        directory = TRACK_B / module
        if directory.is_dir():
            for path in sorted(directory.glob("*.py")):
                out[f"{module}/{path.name}"] = runs.sha256_file(path)
    return out


def _read_json(path: Path):
    return json.loads(Path(path).read_text())


def _paths(command: str, args: dict, root: Path, reference_root: Path) -> tuple[dict, dict]:
    """The files this command reads: ``(name -> path)`` of tracked references and the own-run ids to record."""
    files, ids = {}, {}
    if command == "gate":
        files["wave12_gate.json"] = wave12_run._completed_run(args["ref_gate"], reference_root) / "diagnostics.json"
        files["wave12_eval.npz"] = wave12_run._completed_run(args["ref_eval"], reference_root) / "distributions.npz"
        ids.update(ref_gate=args["ref_gate"], ref_eval=args["ref_eval"])
    elif command == "tune":
        files["diagnostics.json"] = wave12_run._completed_run(args["gate_run"], root) / "diagnostics.json"
        files["wave12_tune.json"] = wave12_run._completed_run(args["ref_tune"], reference_root) / "tune.json"
        files["wave12_tune_f4.json"] = wave12_run._completed_run(args["ref_tune_f4"], reference_root) / "tune.json"
        ids.update(gate_run=args["gate_run"], ref_tune=args["ref_tune"], ref_tune_f4=args["ref_tune_f4"])
    else:
        files["tune.json"] = wave12_run._completed_run(args["tune_run"], root) / "tune.json"
        ids.update(tune_run=args["tune_run"])
    return files, ids


def execute(command: str, run_id: str, *, inputs_dir: Path = DEFAULT_INPUTS, root: Path = PRIVATE_ROOT,
            reference_root: Path = WAVE12_ROOT, loader=study.load_inputs_panel, settings: Settings | None = None,
            ref_gate: str | None = None, ref_eval: str | None = None, gate_run: str | None = None,
            ref_tune: str | None = None, ref_tune_f4: str | None = None, tune_run: str | None = None,
            check_inputs: bool = True, protocol: Path = PROTOCOL, package_dir: Path = PACKAGE_DIR,
            imported: tuple = IMPORTED) -> Path:
    """Run one command in a new private run directory; the manifest records complete / failed. ``package_dir`` is the
    experiment whose sources the run records (an experiment that reuses this one on other windows passes its own and
    lists this one in ``imported``)."""
    if command not in COMMANDS:
        raise ValueError(f"unknown command {command}")
    os.umask(0o077)
    settings = settings or Settings(seed=design.SEED)
    if command != "gate":
        require_frozen(protocol)
    args = {"ref_gate": ref_gate, "ref_eval": ref_eval, "gate_run": gate_run, "ref_tune": ref_tune,
            "ref_tune_f4": ref_tune_f4, "tune_run": tune_run}
    needed = {"gate": ("ref_gate", "ref_eval"), "tune": ("gate_run", "ref_tune", "ref_tune_f4"), "evaluate": ("tune_run",)}
    missing = [name for name in needed[command] if args[name] is None]
    if missing:
        raise ValueError(f"{command} needs {', '.join(missing)}")
    files, ids = _paths(command, args, root, reference_root)
    details = {"command": command, "seed": settings.seed, "splits": design.SPLITS, "settings": asdict(settings),
               "imported_sources": imported_sources(imported), "extra_versions": versions(), **ids,
               "protocol_sha256": runs.sha256_file(protocol) if Path(protocol).exists() else None,
               "reference_sha256": {name: runs.sha256_file(path) for name, path in files.items()}}
    if check_inputs:
        details["inputs_manifest"] = require_complete_inputs(inputs_dir)
    details["input_sha256"] = wave12_run._hashes(inputs_dir) if Path(inputs_dir).is_dir() else {}
    run_dir = runs.new_run_directory(run_id, root)
    started = time.time()
    runs.start_run(run_dir, details, package_dir)
    try:
        loaded = loader(inputs_dir)
        if command == "gate":
            with np.load(files["wave12_eval.npz"]) as arrays:
                keys = {name: arrays[name] for name in ("participant_id", "date", "observed_class")}
            reference = {"gate": _read_json(files["wave12_gate.json"]), "keys": keys}
            runs.write_private_json(run_dir, "diagnostics.json",
                                    clean(study.diagnostics(loaded, settings, reference)), root)
        elif command == "tune":
            gate = _read_json(files["diagnostics.json"])
            references = {"primary": _read_json(files["wave12_tune.json"]), "f4": _read_json(files["wave12_tune_f4.json"])}
            record = study.tune(loaded, settings, gate["retained_thresholds"], gate["retained_event_thresholds"],
                                references)
            runs.write_private_json(run_dir, "tune.json", clean(record), root)
        else:
            report, arrays = study.evaluate_run(loaded, settings, _read_json(files["tune.json"]))
            wave12_run._write_arrays(run_dir, "distributions.npz", arrays, root)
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
        if name == "gate":
            item.add_argument("--ref-gate", default="gate-001", help="the Wave 12 gate run")
            item.add_argument("--ref-eval", default="eval-001", help="the Wave 12 evaluate run (test keys and classes)")
        if name == "tune":
            item.add_argument("--gate-run", default="gate-002")
            item.add_argument("--ref-tune", default="tune-001", help="the Wave 12 tune run of the primary feature set")
            item.add_argument("--ref-tune-f4", default="tune-f4-001", help="the Wave 12 tune run of the F4 feature set")
        if name == "evaluate":
            item.add_argument("--tune-run", default="tune-001")
    args = parser.parse_args(argv)
    keys = ("ref_gate", "ref_eval", "gate_run", "ref_tune", "ref_tune_f4", "tune_run")
    run_dir = execute(args.command, args.run_id, inputs_dir=args.inputs, **{k: getattr(args, k, None) for k in keys})
    manifest = _read_json(run_dir / "manifest.json")
    print(json.dumps({"run_dir": str(run_dir.relative_to(PACKAGE_DIR)), "status": manifest["status"]}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
