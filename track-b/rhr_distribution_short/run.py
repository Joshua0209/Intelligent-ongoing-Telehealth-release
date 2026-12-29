"""Entry points of Wave 12 on short windows: ``gate``, ``tune``, ``evaluate`` and ``export`` (the model file).

Run from the directory that holds the experiment packages (Terra: the checkout root)::

    PYTHONPATH=. python -m rhr_distribution_short.run gate --run-id gate-001
    PYTHONPATH=. python -m rhr_distribution_short.run tune --run-id tune-001 --gate-run gate-001
    PYTHONPATH=. python -m rhr_distribution_short.run evaluate --run-id eval-001 --tune-run tune-001
    PYTHONPATH=. python -m rhr_distribution_short.run export --run-id risk-short-001 --tune-run tune-001
    PYTHONPATH=. python -m rhr_distribution_short.run tune --run-id tune-f4-001 --gate-run gate-001 --features F4

The windows default to ``panel.SHORT_WINDOWS``; every command of one chain must use the same ones (``export`` refuses
a ``tune`` run that used others). ``tune``, ``evaluate`` and ``export`` refuse to run unless ``PROTOCOL.md`` is frozen.
Outputs go to this package's ``.private/runs/<run_id>/``; a run directory is created once and never overwritten.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from rhr_distribution import design, export
from rhr_distribution import run as wave12
from rhr_distribution.design import Settings

from . import panel

PACKAGE_DIR = Path(__file__).resolve().parent
PRIVATE_ROOT = PACKAGE_DIR / ".private"
PROTOCOL = PACKAGE_DIR / "PROTOCOL.md"
COMMANDS = ("gate", "tune", "evaluate", "export")
MODEL_ID = "lgbm-d1-short"


def require_same_windows(run_id: str, settings: Settings, root: Path) -> None:
    """The completed run ``run_id`` (the gate of a ``tune``, the ``tune`` of an ``evaluate``) must have used the feature
    windows of ``settings``: a gate fixes the thresholds from the test counts of one panel and must not steer another."""
    recorded = wave12._read_json(wave12._completed_run(run_id, root) / "run.json").get("settings", {})
    if any(recorded.get(key, getattr(Settings(), key)) != getattr(settings, key) for key in export.WINDOW_KEYS):
        raise ValueError(f"run {run_id} used different feature windows")


def execute(command: str, run_id: str, *, settings: Settings | None = None, inputs_dir: Path = wave12.DEFAULT_INPUTS,
            root: Path = PRIVATE_ROOT, protocol: Path = PROTOCOL, gate_run: str | None = None,
            tune_run: str | None = None, check_inputs: bool = True, model_id: str = MODEL_ID,
            model_version: str | None = None) -> Path:
    """Run one command in a new private run directory under ``root``; returns the run directory."""
    if command not in COMMANDS:
        raise ValueError(f"unknown command {command}")
    settings = settings or panel.short_settings()
    if command == "export":
        if tune_run is None:
            raise ValueError("export needs --tune-run")
        file = export.build_real(run_id, tune_run, inputs_dir=inputs_dir, root=root, loader=panel.load_real(settings),
                                 settings=settings, model_id=model_id, model_version=model_version,
                                 check_inputs=check_inputs, protocol=protocol, package_dir=PACKAGE_DIR)
        return file.parent
    if command == "tune" and gate_run is not None:
        require_same_windows(gate_run, settings, root)
    if command == "evaluate" and tune_run is not None:
        require_same_windows(tune_run, settings, root)
    return wave12.execute(command, run_id, inputs_dir=inputs_dir, root=root, protocol=protocol, settings=settings,
                          loader=lambda directory: panel.load_inputs_panel(directory, settings), gate_run=gate_run,
                          tune_run=tune_run, check_inputs=check_inputs, package_dir=PACKAGE_DIR,
                          imported=(*wave12.IMPORTED, "rhr_distribution"))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in COMMANDS:
        item = sub.add_parser(name)
        item.add_argument("--run-id", required=True)
        item.add_argument("--inputs", type=Path, default=wave12.DEFAULT_INPUTS)
        item.add_argument("--features", choices=sorted(design.FEATURE_SETS), default="primary",
                          help="'F4' is the descriptive feature set Wave 14 pairs with; use fresh run ids for it")
        for key, value in panel.SHORT_WINDOWS.items():
            item.add_argument("--" + key.replace("_", "-"), type=int, default=value, dest=key)
        if name == "tune":
            item.add_argument("--gate-run", default="gate-001")
        if name in ("evaluate", "export"):
            item.add_argument("--tune-run", default="tune-001")
        if name == "export":
            item.add_argument("--model-id", default=MODEL_ID, help="what the dashboard's model variable shows")
            item.add_argument("--model-version", help="default: the run id")
    args = parser.parse_args(argv)
    settings = panel.short_settings(features=args.features, **{key: getattr(args, key) for key in panel.SHORT_WINDOWS})
    run_dir = execute(args.command, args.run_id, settings=settings, inputs_dir=args.inputs,
                      gate_run=getattr(args, "gate_run", None), tune_run=getattr(args, "tune_run", None),
                      model_id=getattr(args, "model_id", MODEL_ID), model_version=getattr(args, "model_version", None))
    manifest = wave12._read_json(run_dir / "manifest.json")
    print(json.dumps({"run_dir": str(run_dir.relative_to(PACKAGE_DIR)), "status": manifest["status"]}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
