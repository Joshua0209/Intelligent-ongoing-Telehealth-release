#!/usr/bin/env python3
"""Fail when a change adds a file that must stay out of the repository.

    check_paths.py --base origin/main --head HEAD    files a pull request adds or modifies
    check_paths.py --all                             every file in the repository

`.gitignore` keeps these out of normal commits; this catches `git add -f`.
Research data and sensor databases can identify people (docs/shared.md).
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Iterable
from pathlib import PurePosixPath

from changes import all_files, changed_files

LOCAL_DIRS = {".venv", "venv", ".pio", "node_modules", "__pycache__", ".pytest_cache", ".ruff_cache"}
DATABASE_SUFFIXES = (".db", ".db-wal", ".db-shm", ".sqlite", ".sqlite3")
KEY_SUFFIXES = (".pem", ".key", ".p12", ".pfx")
DATA_SUFFIXES = (".csv", ".parquet")
ENV_TEMPLATE_SUFFIXES = (".example", ".sample", ".template")


def violation(path: str) -> str | None:
    """Why `path` must not be committed, or None."""
    pure = PurePosixPath(path)
    name = pure.name
    if pure.parts[0] == "IOT":
        return "IOT/ holds authorised research data and is never committed (docs/shared.md)"
    if ".private" in pure.parts:
        return ".private/ holds restricted research outputs and is never committed (track-b/AGENTS.md)"
    if LOCAL_DIRS & set(pure.parts):
        return "local environment or build output"
    if name.endswith(DATABASE_SUFFIXES):
        return "SQLite database; it holds raw device lines and readings"
    if name.endswith(KEY_SUFFIXES):
        return "key material"
    if (name == ".env" or name.startswith(".env.")) and not name.endswith(ENV_TEMPLATE_SUFFIXES):
        return "environment file; commit a *.example template instead"
    if name.endswith(DATA_SUFFIXES):
        return "data table; generate fixtures inside tests, and keep research data in IOT/"
    return None


def violations(paths: Iterable[str]) -> list[tuple[str, str]]:
    return [(path, reason) for path in paths if (reason := violation(path))]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base")
    parser.add_argument("--head")
    parser.add_argument("--all", action="store_true")
    args = parser.parse_args(argv)
    if args.all == bool(args.base):
        parser.error("give either --all or --base")

    if args.all:
        paths = all_files()
    else:
        paths = [c.path for c in changed_files(args.base, args.head) if c.status != "D"]

    found = violations(paths)
    for path, reason in found:
        print(f"{path}: {reason}")
    print(f"checked {len(paths)} file(s), {len(found)} not allowed")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
