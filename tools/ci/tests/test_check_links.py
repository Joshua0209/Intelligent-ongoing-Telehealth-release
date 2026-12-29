from __future__ import annotations

from pathlib import Path

import pytest

from check_links import anchors, check_file, slugify


def write(root: Path, name: str, text: str) -> Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def problems(root: Path, name: str) -> list[str]:
    anchors.cache_clear()
    return check_file(root / name, root)


@pytest.mark.parametrize(
    ("heading", "slug"),
    [
        ("USB 序列協定 v2", "usb-序列協定-v2"),
        ("2. Pi 本機保存與故障", "2-pi-本機保存與故障"),
        ("NABCDRV 期末報告草稿", "nabcdrv-期末報告草稿"),
        ("Hello, `World`!", "hello-world"),
        ("[Link text](http://x.y) tail", "link-text-tail"),
        ("snake_case and -dash", "snake_case-and--dash"),
    ],
)
def test_slugs_follow_github(heading: str, slug: str):
    assert slugify(heading) == slug


def test_valid_relative_links_and_anchors_pass(tmp_path: Path):
    write(tmp_path, "docs/a.md", "# Top\n\n## 第二節 Part\n")
    write(tmp_path, "docs/img.png", "")
    write(tmp_path, "docs/b.md", "[x](a.md) [y](a.md#第二節-part) [z](#own) [i](img.png) [d](../docs/)\n\n# Own\n")
    assert problems(tmp_path, "docs/b.md") == []


def test_missing_file_is_reported_with_its_line(tmp_path: Path):
    write(tmp_path, "a.md", "ok\n\n[gone](missing.md)\n")
    assert problems(tmp_path, "a.md") == ["a.md:3: missing.md does not exist"]


def test_missing_anchor_is_reported(tmp_path: Path):
    write(tmp_path, "a.md", "# Real\n")
    write(tmp_path, "b.md", "[x](a.md#fake) [y](#nothing)\n")
    assert problems(tmp_path, "b.md") == [
        "b.md:1: a.md#fake has no heading for #fake",
        "b.md:1: #nothing has no heading for #nothing",
    ]


def test_duplicate_headings_get_numbered_anchors(tmp_path: Path):
    write(tmp_path, "a.md", "# Same\n\n# Same\n")
    write(tmp_path, "b.md", "[1](a.md#same) [2](a.md#same-1) [3](a.md#same-2)\n")
    assert problems(tmp_path, "b.md") == ["b.md:1: a.md#same-2 has no heading for #same-2"]


def test_links_in_code_are_ignored_but_headings_with_code_keep_their_text(tmp_path: Path):
    write(tmp_path, "a.md", "## The `run` command\n")
    write(
        tmp_path,
        "b.md",
        "```\n[fenced](nope.md)\n```\n\n`[inline](nope.md)` and [real](a.md#the-run-command)\n\n~~~md\n[tilde](nope.md)\n~~~\n",
    )
    assert problems(tmp_path, "b.md") == []


def test_headings_inside_fences_are_not_anchors(tmp_path: Path):
    write(tmp_path, "a.md", "```\n# not a heading\n```\n")
    write(tmp_path, "b.md", "[x](a.md#not-a-heading)\n")
    assert len(problems(tmp_path, "b.md")) == 1


def test_external_links_are_not_fetched(tmp_path: Path):
    write(tmp_path, "a.md", "[x](https://example.invalid/a) [m](mailto:a@b.c) [t](tel:123)\n")
    assert problems(tmp_path, "a.md") == []


def test_links_cannot_escape_the_repository(tmp_path: Path):
    repo = tmp_path / "repo"
    write(tmp_path, "outside.md", "x\n")
    write(repo, "a.md", "[x](../outside.md)\n")
    assert problems(repo, "a.md") == ["a.md:1: ../outside.md does not exist"]


def test_percent_encoded_and_titled_links_resolve(tmp_path: Path):
    write(tmp_path, "a b.md", "# H\n")
    write(tmp_path, "c.md", '[x](a%20b.md "title") [y](<a b.md#h>)\n')
    assert problems(tmp_path, "c.md") == []


def test_root_relative_links_resolve_from_the_repository_root(tmp_path: Path):
    write(tmp_path, "docs/a.md", "x\n")
    write(tmp_path, "deep/er/b.md", "[x](/docs/a.md) [y](/docs/none.md)\n")
    assert problems(tmp_path, "deep/er/b.md") == ["deep/er/b.md:1: /docs/none.md does not exist"]
