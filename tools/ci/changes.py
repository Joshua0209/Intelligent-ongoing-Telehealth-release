"""Files a change touches, read from git.

`changed_files(base, head)` is what a pull request changes relative to its base.
Without `head` it is what the working tree (including untracked files) changes
relative to `base`, so the same rules can be tried locally before pushing.
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Change:
    """`status` is "A", "M" or "D". A rename is a "D" of the old path and an "A" of the new one."""

    status: str
    path: str


def git(*args: str, cwd: Path | str = ".") -> str:
    result = subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)
    return result.stdout


def parse_name_status(output: str) -> list[Change]:
    fields = output.split("\0")
    if fields and fields[-1] == "":
        fields.pop()
    if len(fields) % 2:
        raise ValueError(f"unexpected `git diff --name-status -z` output: {fields!r}")
    # Type changes (T) and anything else that is not an add or delete count as modifications.
    return [Change(status if status in ("A", "D") else "M", path) for status, path in zip(fields[::2], fields[1::2])]


def changed_files(base: str, head: str | None = None, *, cwd: Path | str = ".") -> list[Change]:
    diff = ["diff", "--name-status", "-z", "--no-renames"]
    if head is not None:
        return parse_name_status(git(*diff, f"{base}...{head}", cwd=cwd))

    merge_base = git("merge-base", base, "HEAD", cwd=cwd).strip()
    changes = {c.path: c for c in parse_name_status(git(*diff, merge_base, cwd=cwd))}
    for path in git("ls-files", "-z", "--others", "--exclude-standard", cwd=cwd).split("\0"):
        if path:
            changes[path] = Change("A", path)
    return sorted(changes.values(), key=lambda c: c.path)


def all_files(*, cwd: Path | str = ".") -> list[str]:
    """Every file that is, or would be, in the repository."""
    listed = git("ls-files", "-z", "--cached", "--others", "--exclude-standard", cwd=cwd)
    return sorted({path for path in listed.split("\0") if path})
