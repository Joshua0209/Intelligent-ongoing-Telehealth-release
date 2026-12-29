from __future__ import annotations

import pytest

from check_paths import violation, violations


@pytest.mark.parametrize(
    "path",
    [
        "IOT/2020_Garmin_elder/Garmin_2020_2024_combined.csv",
        "IOT/readme.txt",
        ".private/manifest.json",
        "track-b/example/.private/report.md",
        "track-a/edge/telehealth.db",
        "telehealth.db-wal",
        "x/y/data.sqlite3",
        "track-a/edge/.venv/bin/python",
        "track-a/firmware/.pio/build/uno-fast/firmware.hex",
        ".env",
        "deploy/.env.production",
        "certs/server.pem",
        "id.key",
        "bundle.p12",
        "track-b/rhr_common/garmin.csv",
        "air/daily.parquet",
    ],
)
def test_forbidden_paths_are_reported_with_a_reason(path: str):
    assert violation(path)


@pytest.mark.parametrize(
    "path",
    [
        "README.md",
        ".env.example",
        "track-a/edge/systemd/telehealth-edge.env.example",
        "docs/resources/papers/paper.pdf",
        "docs/resources/course/form.docx",
        "track-a/edge/telehealth_edge/store.py",
        "track-a/firmware/diagram.json",
        "docs/IOT-notes.md",
        "track-a/edge/environment.py",
    ],
)
def test_ordinary_files_pass(path: str):
    assert violation(path) is None


def test_violations_pairs_each_path_with_its_reason():
    found = violations(["README.md", "a/b.db", "IOT/x"])
    assert [path for path, _ in found] == ["a/b.db", "IOT/x"]
