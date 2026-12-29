from __future__ import annotations

from pathlib import Path

import pytest

import plan as planner
from changes import Change
from plan import plan_for, plan_for_everything, render_summary

NOTHING = {
    "docs": False,
    "workflows": False,
    "tools": False,
    "lint": False,
    "edge_audit": False,
    "firmware_build": False,
    "firmware_static": False,
    "cloud": False,
    "experiments": False,
}


def modified(*paths: str) -> list[Change]:
    return [Change("M", path) for path in paths]


def plan(edge_root: Path, changes: list[Change]):
    return plan_for(changes, repo_root=edge_root.parents[1])


def test_a_documentation_edit_runs_only_the_link_check(edge_root: Path):
    result = plan(edge_root, modified("docs/track-a/spec.md"))
    assert result.flags == {**NOTHING, "docs": True}
    assert result.edge_tests == ""


def test_deleting_any_file_rechecks_links_because_documents_may_point_at_it(edge_root: Path):
    result = plan(edge_root, [Change("D", "docs/resources/course/form.docx")])
    assert result.flags == {**NOTHING, "docs": True}


def test_an_edge_source_edit_runs_lint_and_only_the_tests_that_reach_it(edge_root: Path):
    result = plan(edge_root, modified("track-a/edge/telehealth_edge/web/app.py"))
    assert result.flags == {**NOTHING, "lint": True}
    assert result.edge_tests == "tests/test_web.py"


def test_an_edge_readme_edit_runs_no_edge_tests(edge_root: Path):
    result = plan(edge_root, modified("track-a/edge/README.md"))
    assert result.edge_tests == ""
    assert result.flags == {**NOTHING, "docs": True}


def test_edge_dependency_changes_run_the_audit_and_every_test(edge_root: Path):
    result = plan(edge_root, modified("track-a/edge/pyproject.toml"))
    assert result.flags == {**NOTHING, "edge_audit": True}
    assert result.edge_tests == "ALL"


def test_firmware_wokwi_files_need_the_static_checks_but_no_compile(edge_root: Path):
    result = plan(edge_root, modified("track-a/firmware/diagram.json", "track-a/firmware/scenarios/sensor-changes.yaml"))
    assert result.flags == {**NOTHING, "firmware_static": True}
    assert result.edge_tests == ""


@pytest.mark.parametrize("path", ["track-a/firmware/src/main.cpp", "track-a/firmware/platformio.ini"])
def test_firmware_sources_need_a_compile_and_the_static_checks(edge_root: Path, path: str):
    result = plan(edge_root, modified(path))
    assert result.flags == {**NOTHING, "firmware_build": True, "firmware_static": True}


def test_a_firmware_readme_edit_builds_nothing(edge_root: Path):
    assert plan(edge_root, modified("track-a/firmware/README.md")).flags == {**NOTHING, "docs": True}


def test_cloud_edits_run_the_cloud_tests_and_lint_but_no_edge_tests(edge_root: Path):
    result = plan(edge_root, modified("track-a/cloud/telehealth_cloud/store.py"))
    assert result.flags == {**NOTHING, "cloud": True, "lint": True}
    assert result.edge_tests == ""


def test_a_cloud_readme_edit_runs_no_cloud_tests(edge_root: Path):
    assert plan(edge_root, modified("track-a/cloud/README.md")).flags == {**NOTHING, "docs": True}


@pytest.mark.parametrize(
    "path",
    [
        "track-b/rhr_common/panels.py",
        "track-b/rhr_common/calendar_tw.json",
        "track-b/rhr_distribution/study.py",
    ],
)
def test_experiment_changes_run_synthetic_checks(edge_root: Path, path: str):
    result = plan(edge_root, modified(path))
    assert result.flags == {**NOTHING, "experiments": True, "lint": path.endswith(".py")}
    assert result.edge_tests == ""


def test_experiment_documentation_does_not_run_models(edge_root: Path):
    result = plan(edge_root, modified("track-b/rhr_distribution/PROTOCOL.md"))
    assert result.flags == {**NOTHING, "docs": True}


def test_the_lint_config_relints_python_everywhere(edge_root: Path):
    result = plan(edge_root, modified("ruff.toml"))
    assert result.flags == {**NOTHING, "lint": True, "tools": True}


def test_ci_helper_edits_run_only_their_own_tests_and_lint(edge_root: Path):
    result = plan(edge_root, modified("tools/ci/plan.py"))
    assert result.flags == {**NOTHING, "tools": True, "lint": True}
    assert result.edge_tests == ""


def test_workflow_edits_run_actionlint(edge_root: Path):
    assert plan(edge_root, modified(".github/dependabot.yml")).flags == {**NOTHING, "workflows": True}


@pytest.mark.parametrize(
    ("pipeline", "expected", "edge_tests"),
    [
        (".github/workflows/_track-a-edge.yml", {"edge_audit": True}, "ALL"),
        (".github/workflows/_track-a-firmware.yml", {"firmware_build": True, "firmware_static": True}, ""),
        (".github/workflows/_track-a-cloud.yml", {"cloud": True}, ""),
        (".github/workflows/_track-b-experiments.yml", {"experiments": True}, ""),
    ],
)
def test_a_component_pipeline_edit_runs_that_component_in_full(edge_root, pipeline, expected, edge_tests):
    result = plan(edge_root, modified(pipeline))
    assert result.flags == {**NOTHING, "workflows": True, **expected}
    assert result.edge_tests == edge_tests


def test_editing_the_orchestrator_runs_everything(edge_root: Path):
    result = plan(edge_root, modified(".github/workflows/ci.yml"))
    assert result.flags == plan_for_everything().flags
    assert result.edge_tests == "ALL"


def test_a_full_run_plans_every_job():
    result = plan_for_everything()
    assert all(result.flags.values()) and set(result.flags) == set(NOTHING)
    assert result.edge_tests == "ALL"


def test_unsafe_test_paths_fall_back_to_all_tests(edge_root: Path):
    (edge_root / "tests" / "test_x;y.py").write_text("from telehealth_edge.config import Y\n")
    result = plan(edge_root, [Change("A", "track-a/edge/tests/test_x;y.py")])
    assert result.edge_tests == "ALL"


def test_outputs_are_flat_strings_for_github_actions(edge_root: Path):
    outputs = plan(edge_root, modified("track-a/edge/telehealth_edge/web/app.py")).outputs()
    assert outputs["lint"] == "true" and outputs["docs"] == "false"
    assert outputs["edge_tests"] == "tests/test_web.py"
    assert set(outputs) == set(NOTHING) | {"edge_tests"}


def test_summary_names_what_triggered_each_job(edge_root: Path):
    text = render_summary(plan(edge_root, modified("track-a/edge/telehealth_edge/web/app.py")))
    assert "| `lint` | run | `track-a/edge/telehealth_edge/web/app.py` |" in text
    assert "| `docs` | skip |" in text
    assert "`tests/test_web.py`" in text


def test_main_requires_exactly_one_mode():
    for argv in ([], ["--all", "--base", "main"]):
        with pytest.raises(SystemExit):
            planner.main(argv)


def test_main_writes_github_outputs_and_a_summary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    output, summary = tmp_path / "output", tmp_path / "summary"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))

    assert planner.main(["--all"]) == 0

    lines = output.read_text().splitlines()
    assert "edge_tests=ALL" in lines and "docs=true" in lines
    assert all("=" in line for line in lines)
    assert summary.read_text().startswith("### CI plan")
