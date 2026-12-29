from __future__ import annotations

from pathlib import Path

import pytest

from changes import Change
from edge_tests import ALL, select

REAL_EDGE = Path(__file__).resolve().parents[3] / "track-a" / "edge"


def modified(*paths: str) -> list[Change]:
    return [Change("M", path) for path in paths]


def test_a_leaf_module_selects_only_the_tests_that_reach_it(edge_root: Path):
    assert select(modified("telehealth_edge/web/app.py"), edge_root) == ["tests/test_web.py"]


def test_selection_follows_imports_transitively(edge_root: Path):
    # protocol <- store, ingest, replay; store <- web.app; ingest <- test_ingest
    assert select(modified("telehealth_edge/protocol.py"), edge_root) == [
        "tests/test_ingest.py",
        "tests/test_protocol.py",
        "tests/test_replay.py",
        "tests/test_store_fixture.py",
        "tests/test_web.py",
    ]


def test_relative_imports_of_sibling_modules_count(edge_root: Path):
    # timeline does `from . import clock`
    assert select(modified("telehealth_edge/clock.py"), edge_root) == ["tests/test_timeline.py", "tests/test_web.py"]


def test_a_test_that_only_requests_a_fixture_follows_the_modules_behind_it(edge_root: Path):
    assert "tests/test_store_fixture.py" in select(modified("telehealth_edge/store.py"), edge_root)


def test_changing_conftest_selects_only_tests_that_use_it(edge_root: Path):
    assert select(modified("tests/conftest.py"), edge_root) == ["tests/test_ingest.py", "tests/test_store_fixture.py"]


def test_a_changed_test_file_selects_itself(edge_root: Path):
    assert select(modified("tests/test_config.py"), edge_root) == ["tests/test_config.py"]


def test_data_files_count_as_a_change_to_the_module_that_reads_them(edge_root: Path):
    assert select(modified("scenarios/walk.scenario"), edge_root) == ["tests/test_replay.py"]


def test_changes_are_unioned(edge_root: Path):
    assert select(modified("tests/test_config.py", "telehealth_edge/web/app.py"), edge_root) == [
        "tests/test_config.py",
        "tests/test_web.py",
    ]


@pytest.mark.parametrize(
    "change",
    [
        Change("M", "telehealth_edge/cli.py"),  # no test reaches it, so its change is unobserved
        Change("M", "pyproject.toml"),
        Change("M", "telehealth_edge/__init__.py"),
        Change("M", "telehealth_edge/web/__init__.py"),
        Change("D", "telehealth_edge/clock.py"),
        Change("M", "setup.cfg"),
        Change("M", "telehealth_edge/notes.txt"),
        Change("A", "telehealth_edge/brand_new.py"),  # nothing imports it yet and no new test accompanies it
    ],
    ids=lambda change: f"{change.status} {change.path}",
)
def test_what_the_import_graph_cannot_explain_selects_everything(edge_root: Path, change: Change):
    (edge_root / "telehealth_edge" / "brand_new.py").write_text("")
    assert select([change], edge_root) == ALL


def test_files_no_test_reads_select_nothing(edge_root: Path):
    assert select(modified("README.md", "systemd/unit.service"), edge_root) == []


def test_one_unexplained_change_makes_the_whole_selection_all(edge_root: Path):
    assert select(modified("telehealth_edge/web/app.py", "pyproject.toml"), edge_root) == ALL


def test_a_new_module_with_its_new_test_is_not_everything(edge_root: Path):
    (edge_root / "telehealth_edge" / "fresh.py").write_text("Z = 1\n")
    (edge_root / "tests" / "test_fresh.py").write_text("from telehealth_edge.fresh import Z\n")
    changes = [Change("A", "telehealth_edge/fresh.py"), Change("A", "tests/test_fresh.py")]
    assert select(changes, edge_root) == ["tests/test_fresh.py"]


def test_autouse_conftest_fixture_makes_every_test_depend_on_conftest(edge_root: Path):
    (edge_root / "tests" / "conftest.py").write_text(
        "import pytest\n@pytest.fixture(autouse=True)\ndef always():\n    pass\n"
    )
    assert select(modified("tests/conftest.py"), edge_root) == sorted(
        f"tests/{path.name}" for path in (edge_root / "tests").glob("test_*.py")
    )


def test_the_real_edge_tree_resolves_every_source_file_to_existing_tests():
    for source in sorted((REAL_EDGE / "telehealth_edge").rglob("*.py")):
        relative = source.relative_to(REAL_EDGE).as_posix()
        selected = select(modified(relative), REAL_EDGE)
        assert selected == ALL or all((REAL_EDGE / test).is_file() for test in selected), relative
