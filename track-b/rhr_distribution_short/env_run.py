"""Entry points of Wave 14 (does the station environment add to the distribution forecast?) on the short windows.

Wave 14's code and protocol are unchanged; only the panel's windows (7-day baseline, any amount of history) and the Wave 12
runs it is paired with differ: here they are the short chain's own ``gate-001``, ``eval-001``, ``tune-001`` and
``tune-f4-001`` (``python -m rhr_distribution_short.run``, the last with ``--features F4``), read from
``.private/runs``. This experiment's own runs go to ``.private/env/runs``. Run from the directory that holds the
experiment packages (Terra: the checkout root)::

    PYTHONPATH=. python -m rhr_distribution_short.env_run gate --run-id gate-002
    PYTHONPATH=. python -m rhr_distribution_short.env_run tune --run-id tune-001 --gate-run gate-002
    PYTHONPATH=. python -m rhr_distribution_short.env_run evaluate --run-id eval-001 --tune-run tune-001

``tune`` and ``evaluate`` refuse to run unless ``PROTOCOL_ENV.md`` is frozen.
"""
from __future__ import annotations

import argparse
import json
import sys
from dataclasses import replace
from pathlib import Path

from rhr_distribution.design import Settings
from rhr_distribution_env import design as env_design
from rhr_distribution_env import run as wave14

from . import panel
from . import run as short_run

PACKAGE_DIR = Path(__file__).resolve().parent
PRIVATE_ROOT = short_run.PRIVATE_ROOT / "env"
PROTOCOL = PACKAGE_DIR / "PROTOCOL_ENV.md"
REFERENCE_KEYS = ("ref_gate", "ref_eval", "gate_run", "ref_tune", "ref_tune_f4", "tune_run")


def env_settings(**changes) -> Settings:
    """Wave 14's settings (its seed) with the short windows."""
    return replace(Settings(seed=env_design.SEED), **{**panel.SHORT_WINDOWS, **changes})


def execute(command: str, run_id: str, *, settings: Settings | None = None, inputs_dir: Path = wave14.DEFAULT_INPUTS,
            root: Path = PRIVATE_ROOT, reference_root: Path = short_run.PRIVATE_ROOT, protocol: Path = PROTOCOL,
            check_inputs: bool = True, **references) -> Path:
    """Run one Wave 14 command on the short windows; ``references`` are Wave 14's (``ref_gate``, ``ref_eval``,
    ``gate_run``, ``ref_tune``, ``ref_tune_f4``, ``tune_run``)."""
    settings = settings or env_settings()
    return wave14.execute(command, run_id, inputs_dir=inputs_dir, root=root, reference_root=reference_root,
                          loader=lambda directory: panel.load_inputs_panel(directory, settings), settings=settings,
                          check_inputs=check_inputs, protocol=protocol, package_dir=PACKAGE_DIR,
                          imported=(*wave14.IMPORTED, "rhr_distribution_env"), **references)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in wave14.COMMANDS:
        item = sub.add_parser(name)
        item.add_argument("--run-id", required=True)
        item.add_argument("--inputs", type=Path, default=wave14.DEFAULT_INPUTS)
        if name == "gate":
            item.add_argument("--ref-gate", default="gate-001", help="the short chain's gate run")
            item.add_argument("--ref-eval", default="eval-001", help="the short chain's evaluate run (test keys, classes)")
        if name == "tune":
            item.add_argument("--gate-run", default="gate-002")
            item.add_argument("--ref-tune", default="tune-001", help="the short chain's tune run (S + G)")
            item.add_argument("--ref-tune-f4", default="tune-f4-001", help="the short chain's F4 tune run")
        if name == "evaluate":
            item.add_argument("--tune-run", default="tune-001")
    args = parser.parse_args(argv)
    run_dir = execute(args.command, args.run_id, inputs_dir=args.inputs,
                      **{key: getattr(args, key, None) for key in REFERENCE_KEYS})
    manifest = json.loads((run_dir / "manifest.json").read_text())
    print(json.dumps({"run_dir": str(run_dir.relative_to(PACKAGE_DIR)), "status": manifest["status"]}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
