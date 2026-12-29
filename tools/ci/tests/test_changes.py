from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from changes import Change, all_files, changed_files, parse_name_status


def run(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=repo, check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    run(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / ".gitignore").write_text("ignored.txt\n")
    (tmp_path / "keep.md").write_text("keep\n")
    (tmp_path / "old name.md").write_text("some long enough content to be detected as a rename\n" * 5)
    run(tmp_path, "add", ".")
    run(tmp_path, "commit", "-q", "-m", "base")
    run(tmp_path, "checkout", "-q", "-b", "topic")
    return tmp_path


def test_a_rename_is_a_delete_plus_an_add(repo: Path):
    run(repo, "mv", "old name.md", "new.md")
    (repo / "keep.md").write_text("changed\n")
    run(repo, "commit", "-qam", "topic")

    assert changed_files("main", "topic", cwd=repo) == [
        Change("M", "keep.md"),
        Change("A", "new.md"),
        Change("D", "old name.md"),
    ]


def test_only_the_branch_side_counts_when_the_base_moved_on(repo: Path):
    (repo / "mine.md").write_text("mine\n")
    run(repo, "add", ".")
    run(repo, "commit", "-q", "-m", "mine")
    run(repo, "checkout", "-q", "main")
    (repo / "theirs.md").write_text("theirs\n")
    run(repo, "add", ".")
    run(repo, "commit", "-q", "-m", "theirs")

    assert changed_files("main", "topic", cwd=repo) == [Change("A", "mine.md")]


def test_working_tree_mode_sees_uncommitted_untracked_and_staged_files(repo: Path):
    (repo / "keep.md").write_text("edited\n")
    (repo / "untracked.py").write_text("x = 1\n")
    (repo / "ignored.txt").write_text("nope\n")
    run(repo, "rm", "-q", "old name.md")

    assert changed_files("main", cwd=repo) == [
        Change("M", "keep.md"),
        Change("D", "old name.md"),
        Change("A", "untracked.py"),
    ]


def test_all_files_lists_tracked_and_untracked_but_not_ignored(repo: Path):
    (repo / "untracked.py").write_text("x = 1\n")
    (repo / "ignored.txt").write_text("nope\n")
    assert all_files(cwd=repo) == [".gitignore", "keep.md", "old name.md", "untracked.py"]


def test_non_ascii_paths_survive(repo: Path):
    (repo / "中文 檔.md").write_text("x\n")
    assert Change("A", "中文 檔.md") in changed_files("main", cwd=repo)


def test_parse_rejects_truncated_output():
    with pytest.raises(ValueError):
        parse_name_status("M\0a.md\0A\0")


def test_type_changes_count_as_modifications():
    assert parse_name_status("T\0a.md\0") == [Change("M", "a.md")]
