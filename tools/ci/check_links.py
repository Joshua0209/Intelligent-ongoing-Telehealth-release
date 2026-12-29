#!/usr/bin/env python3
"""Check that relative links and heading anchors in Markdown files resolve.

    check_links.py            every Markdown file in the repository

External links (http, mailto, ...) are not fetched. Anchors follow GitHub's
heading slugs. Reference-style links are not checked.
"""

from __future__ import annotations

import re
import sys
import unicodedata
from functools import cache
from pathlib import Path
from urllib.parse import unquote, urlsplit

from changes import all_files

REPO_ROOT = Path(__file__).resolve().parents[2]

FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
HEADING = re.compile(r"^ {0,3}#{1,6}[ \t]+(.+?)[ \t]*#*[ \t]*$")
INLINE_CODE = re.compile(r"`[^`\n]*`")
LINK = re.compile(r"!?\[(?:[^\]\\]|\\.)*\]\(\s*(<[^>]*>|[^)\s]*)(?:\s+(?:\"[^\"]*\"|'[^']*'))?\s*\)")
EXTERNAL = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")


def content_lines(text: str, *, strip_inline_code: bool):
    """(line number, line) outside fenced code blocks."""
    fence: str | None = None
    for number, line in enumerate(text.splitlines(), start=1):
        marker = FENCE.match(line)
        if fence:
            if marker and marker.group(1)[0] == fence[0] and len(marker.group(1)) >= len(fence):
                fence = None
            continue
        if marker:
            fence = marker.group(1)
            continue
        yield number, INLINE_CODE.sub("", line) if strip_inline_code else line


def slugify(heading: str) -> str:
    heading = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", heading)
    heading = re.sub(r"<[^>]+>", "", heading).lower()
    kept = (c for c in heading if c in " -" or unicodedata.category(c)[0] in "LMN" or unicodedata.category(c) == "Pc")
    return "".join(kept).replace(" ", "-")


@cache
def anchors(path: Path) -> frozenset[str]:
    seen: dict[str, int] = {}
    found = set()
    for _, line in content_lines(path.read_text(encoding="utf-8"), strip_inline_code=False):
        if match := HEADING.match(line):
            slug = slugify(match.group(1))
            count = seen.get(slug, 0)
            seen[slug] = count + 1
            found.add(slug if count == 0 else f"{slug}-{count}")
    return frozenset(found)


def check_file(path: Path, repo_root: Path) -> list[str]:
    problems = []
    for number, line in content_lines(path.read_text(encoding="utf-8"), strip_inline_code=True):
        for match in LINK.finditer(line):
            target = match.group(1).strip("<>")
            if not target or EXTERNAL.match(target):
                continue
            parts = urlsplit(target)
            raw_path, fragment = unquote(parts.path), unquote(parts.fragment)
            if raw_path.startswith("/"):
                resolved = (repo_root / raw_path.lstrip("/")).resolve()
            else:
                resolved = (path.parent / raw_path).resolve() if raw_path else path.resolve()
            where = f"{path.relative_to(repo_root).as_posix()}:{number}"
            if not resolved.is_relative_to(repo_root.resolve()) or not resolved.exists():
                problems.append(f"{where}: {target} does not exist")
            elif fragment and resolved.suffix == ".md" and fragment.lower() not in anchors(resolved):
                problems.append(f"{where}: {target} has no heading for #{fragment}")
    return problems


def main() -> int:
    anchors.cache_clear()
    files = [REPO_ROOT / p for p in all_files(cwd=REPO_ROOT) if p.endswith(".md") and (REPO_ROOT / p).is_file()]
    problems = [problem for path in files for problem in check_file(path, REPO_ROOT)]
    print("\n".join(problems))
    print(f"checked {len(files)} file(s), {len(problems)} broken link(s)")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
