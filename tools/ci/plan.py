#!/usr/bin/env python3
"""Decide which CI jobs a change needs.

    plan.py --base origin/main --head HEAD    what a pull request would run
    plan.py --base origin/main                the same for the working tree, uncommitted files included
    plan.py --all                             everything (pushes to main or a release branch, manual runs)

Prints `name=value` lines. In GitHub Actions they are appended to $GITHUB_OUTPUT
and a table of what triggered each job goes to $GITHUB_STEP_SUMMARY.

Adding a job: add a flag to FLAGS with the paths that need it, then read
`needs.plan.outputs.<flag>` in ci.yml. Adding a component means adding its
prefix next to EDGE, FIRMWARE, CLOUD and TRACK_B.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path

import edge_tests
from changes import Change, changed_files

REPO_ROOT = Path(__file__).resolve().parents[2]

EDGE = "track-a/edge"
FIRMWARE = "track-a/firmware"
CLOUD = "track-a/cloud"
TRACK_B = "track-b"
LINT_CONFIG = "ruff.toml"
WORKFLOWS = ".github/workflows"

# Changing a pipeline definition runs what it defines, so the change is exercised before it merges.
PIPELINES = {
    f"{WORKFLOWS}/_track-a-edge.yml": ("edge_tests", "edge_audit"),
    f"{WORKFLOWS}/_track-a-firmware.yml": ("firmware_build", "firmware_static"),
    f"{WORKFLOWS}/_track-a-cloud.yml": ("cloud",),
    f"{WORKFLOWS}/_track-b-experiments.yml": ("experiments",),
}
SAFE_TEST_PATH = re.compile(r"^[A-Za-z0-9_./-]+$")


def under(path: str, prefix: str) -> bool:
    return path.startswith(prefix + "/")


def is_markdown(path: str) -> bool:
    return path.endswith(".md")


Rule = Callable[[Change], bool]

# Boolean jobs: flag -> does this change need it? `edge_tests` is handled separately.
FLAGS: dict[str, Rule] = {
    # A deleted or renamed file may leave a dangling link in any document.
    "docs": lambda c: is_markdown(c.path) or c.status == "D",
    "workflows": lambda c: under(c.path, ".github"),
    "tools": lambda c: under(c.path, "tools") or c.path == LINT_CONFIG,
    "lint": lambda c: c.path.endswith(".py") or c.path == LINT_CONFIG,
    "edge_audit": lambda c: c.path == f"{EDGE}/pyproject.toml",
    "firmware_build": lambda c: under(c.path, f"{FIRMWARE}/src") or c.path == f"{FIRMWARE}/platformio.ini",
    "firmware_static": lambda c: under(c.path, FIRMWARE) and not is_markdown(c.path),
    "cloud": lambda c: under(c.path, CLOUD) and not is_markdown(c.path),
    "experiments": lambda c: under(c.path, TRACK_B) and not is_markdown(c.path),
}


@dataclass
class Plan:
    flags: dict[str, bool]
    edge_tests: str  # "" (none), "ALL", or space-separated paths relative to track-a/edge
    reasons: dict[str, list[str]] = field(default_factory=dict)

    def outputs(self) -> dict[str, str]:
        return {**{name: str(on).lower() for name, on in self.flags.items()}, "edge_tests": self.edge_tests}


def plan_for_everything() -> Plan:
    return Plan({name: True for name in FLAGS}, edge_tests=edge_tests.ALL, reasons={"all": ["full run"]})


def plan_for(changes: Iterable[Change], repo_root: Path = REPO_ROOT) -> Plan:
    changes = list(changes)
    flags = {name: False for name in FLAGS}
    reasons: dict[str, list[str]] = {}

    def note(name: str, path: str) -> None:
        reasons.setdefault(name, []).append(path)

    for change in changes:
        for name, rule in FLAGS.items():
            if rule(change):
                flags[name] = True
                note(name, change.path)

    if any(c.path == f"{WORKFLOWS}/ci.yml" for c in changes):
        return Plan({name: True for name in FLAGS}, edge_tests.ALL, {"all": [f"{WORKFLOWS}/ci.yml"]})

    selection: str | list[str] = []
    edge_changes = [Change(c.status, c.path.removeprefix(f"{EDGE}/")) for c in changes if under(c.path, EDGE)]
    if edge_changes:
        selection = edge_tests.select(edge_changes, repo_root / EDGE)
        note("edge_tests", f"{EDGE}: {len(edge_changes)} file(s)")
    for change in changes:
        for name in PIPELINES.get(change.path, ()):
            note(name, change.path)
            if name == "edge_tests":
                selection = edge_tests.ALL
            else:
                flags[name] = True

    if isinstance(selection, str) or not all(SAFE_TEST_PATH.match(p) for p in selection):
        tests = edge_tests.ALL
    else:
        tests = " ".join(selection)
    return Plan(flags, tests, reasons)


def render_summary(plan: Plan) -> str:
    tests = plan.edge_tests
    selected = tests.split() if tests and tests != edge_tests.ALL else []
    state = "skip" if not tests else "all tests" if not selected else f"{len(selected)} test file(s)"
    rows = [(name, "run" if on else "skip", plan.reasons.get(name)) for name, on in plan.flags.items()]
    rows.append(("edge_tests", state, plan.reasons.get("edge_tests")))
    lines = [f"| `{name}` | {state} | {_cell(paths)} |" for name, state, paths in rows]
    if selected:
        lines.append(f"| | | {'<br>'.join(f'`{path}`' for path in selected)} |")
    return "### CI plan\n\n| job | | triggered by |\n|---|---|---|\n" + "\n".join(lines) + "\n"


def _cell(paths: list[str] | None, limit: int = 4) -> str:
    if not paths:
        return ""
    shown = ", ".join(f"`{p}`" for p in paths[:limit])
    return shown + (f" and {len(paths) - limit} more" if len(paths) > limit else "")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base", help="revision the change is measured against")
    parser.add_argument("--head", help="revision with the change; omit to use the working tree")
    parser.add_argument("--all", action="store_true", help="plan every job")
    args = parser.parse_args(argv)
    if args.all == bool(args.base):
        parser.error("give either --all or --base")

    plan = plan_for_everything() if args.all else plan_for(changed_files(args.base, args.head, cwd=REPO_ROOT))
    lines = [f"{name}={value}" for name, value in plan.outputs().items()]
    print("\n".join(lines))

    if output := os.environ.get("GITHUB_OUTPUT"):
        with open(output, "a", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(render_summary(plan))
    return 0


if __name__ == "__main__":
    sys.exit(main())
