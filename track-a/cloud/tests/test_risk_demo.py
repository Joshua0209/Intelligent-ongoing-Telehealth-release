"""`telehealth-risk-demo`: a made-up participant with forecasts, and nothing else of the database touched."""

from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path

import psycopg
import pytest

from telehealth_cloud.risk import demo

TODAY = date(2027, 3, 1)
OTHER = "someone-elses-watch"
TABLES = ("wearable_summary", "wearable_sample", "wearable_link", "risk_distribution")


def rows_of(conn: psycopg.Connection, user: str) -> dict[str, int]:
    return {table: conn.execute(f"SELECT count(*) FROM {table} WHERE source_user_id = %s", (user,)).fetchone()[0] for table in TABLES}


def seed_as(conn: psycopg.Connection, monkeypatch: pytest.MonkeyPatch, user: str) -> None:
    with monkeypatch.context() as patch:
        patch.setattr(demo, "USER", user)
        demo.seed(conn, today=TODAY)


def test_seeding_gives_the_dashboard_a_participant_with_a_forecast_for_every_recent_day(wearable_db: psycopg.Connection):
    report = demo.seed(wearable_db, today=TODAY, days=100, forecast_days=25)

    assert (report.forecast, report.skipped, report.rows) == (25, 0, 25)  # one distribution a day
    forecasts = wearable_db.execute(
        "SELECT origin_date, model_id FROM risk_distribution_attributed WHERE participant_id = 'demo-1' ORDER BY origin_date"
    ).fetchall()
    assert {row[1] for row in forecasts} == {"lgbm-d1-synthetic"}
    assert [row[0] for row in forecasts] == [TODAY - timedelta(k) for k in range(25, 0, -1)]
    assert wearable_db.execute("SELECT count(*) FROM wearable_sample_attributed WHERE participant_id = 'demo-1'").fetchone()[0] > 0


def test_a_few_days_of_history_forecasts_only_when_asked_and_is_marked(wearable_db: psycopg.Connection):
    assert demo.seed(wearable_db, today=TODAY, days=8, forecast_days=5).forecast == 0  # the model was trained to need 20 days

    report = demo.seed(wearable_db, today=TODAY, days=8, forecast_days=5, min_history_days=3)

    assert (report.forecast, report.short, report.rows) == (5, 5, 5)
    marked = wearable_db.execute("SELECT DISTINCT trained_history_days FROM risk_distribution_attributed").fetchall()
    assert marked == [(20,)]
    assert wearable_db.execute("SELECT max(history_days) FROM risk_distribution_attributed").fetchone()[0] < 20


def test_the_model_given_is_the_one_that_forecasts(wearable_db: psycopg.Connection, tmp_path: Path):
    other = json.loads(demo.DEFAULT_MODEL.read_text())
    other["model_id"] = "someone-elses-model"
    path = tmp_path / "model.json"
    path.write_text(json.dumps(other))

    demo.seed(wearable_db, today=TODAY, model=path, forecast_days=3)

    assert wearable_db.execute("SELECT DISTINCT model_id FROM risk_distribution").fetchall() == [("someone-elses-model",)]


def test_a_model_that_cannot_be_read_stops_the_seed_before_it_changes_anything(wearable_db: psycopg.Connection, tmp_path: Path):
    demo.seed(wearable_db, today=TODAY, forecast_days=3)
    before = rows_of(wearable_db, demo.USER)
    (tmp_path / "other.json").write_text(json.dumps({"schema": "other-model"}))

    with pytest.raises(ValueError, match="not a risk-model.v2 model file"):
        demo.seed(wearable_db, today=TODAY, model=tmp_path / "other.json")

    assert rows_of(wearable_db, demo.USER) == before


def test_seeding_again_replaces_the_demo_and_leaves_every_other_participant_alone(
    wearable_db: psycopg.Connection, monkeypatch: pytest.MonkeyPatch
):
    seed_as(wearable_db, monkeypatch, OTHER)  # another watch with a full series and forecasts
    wearable_db.execute("DELETE FROM risk_distribution WHERE source_user_id = %s", (OTHER,))
    others = rows_of(wearable_db, OTHER)
    assert others["wearable_summary"] > 0 and others["risk_distribution"] == 0

    demo.seed(wearable_db, today=TODAY)
    first = rows_of(wearable_db, demo.USER)
    demo.seed(wearable_db, today=TODAY)

    assert rows_of(wearable_db, demo.USER) == first and first["risk_distribution"] == 25
    assert rows_of(wearable_db, OTHER) == others  # not synced away, and not forecast by a made-up model


def test_removing_the_demo_deletes_all_of_it_and_nothing_else(wearable_db: psycopg.Connection, monkeypatch: pytest.MonkeyPatch):
    seed_as(wearable_db, monkeypatch, OTHER)
    demo.seed(wearable_db, today=TODAY)
    others = rows_of(wearable_db, OTHER)

    assert demo.remove(wearable_db) > 0

    assert set(rows_of(wearable_db, demo.USER).values()) == {0}
    assert rows_of(wearable_db, OTHER) == others


@pytest.mark.parametrize(
    "url",
    [
        "postgresql://u:p@telemetry.abc123.ap-southeast-2.rds.amazonaws.com:5432/telehealth",
        "postgresql://u:p@10.0.3.4:5432/telehealth",
        "postgresql://u:p@localhost,telemetry.example.com/telehealth",
        "host=/var/run/postgresql hostaddr=10.0.0.5 dbname=telehealth",
    ],
)
def test_a_database_that_is_not_local_is_refused_before_anything_connects(
    url: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    def no_connection(*args, **kwargs):
        raise AssertionError("connected")

    monkeypatch.setattr(psycopg, "connect", no_connection)
    assert demo.main(["--database-url", url, "seed"]) == 2
    assert "not on this machine" in capsys.readouterr().err


def test_the_environment_cannot_point_a_local_looking_url_at_another_host(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("PGHOST", "telemetry.example.com")
    with pytest.raises(ValueError, match="not on this machine"):
        demo.check_local("postgresql:///telehealth")
    monkeypatch.setenv("PGHOST", "localhost")
    demo.check_local("postgresql:///telehealth")


@pytest.mark.parametrize("url", ["postgresql://u@localhost/t", "postgresql://u@db:5432/t", "postgresql://u@127.0.0.1/t", "host=/tmp dbname=t"])
def test_a_local_database_or_the_compose_one_is_allowed(url: str, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("PGHOST", raising=False)
    monkeypatch.delenv("PGHOSTADDR", raising=False)
    demo.check_local(url)


def test_the_command_seeds_and_removes_through_a_local_database_url(
    database_url: str, wearable_db: psycopg.Connection, capsys: pytest.CaptureFixture[str]
):
    assert demo.main(["--database-url", database_url, "seed", "--forecast-days", "5"]) == 0
    assert "rows written 5" in capsys.readouterr().out
    assert rows_of(wearable_db, demo.USER)["risk_distribution"] == 5

    assert demo.main(["--database-url", database_url, "seed", "--model", "/nonexistent/model.json"]) == 2
    assert rows_of(wearable_db, demo.USER)["risk_distribution"] == 5  # stopped before it changed anything
    assert demo.main(["--database-url", database_url, "remove"]) == 0
    assert set(rows_of(wearable_db, demo.USER).values()) == {0}
