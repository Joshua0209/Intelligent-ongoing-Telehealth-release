"""`wearable predict` with a `risk-model.v2` model: the distribution of tomorrow's RHR is stored, attributed and deleted."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

import psycopg
import pytest

from telehealth_cloud import wearable_store as store
from telehealth_cloud.cli import main
from telehealth_cloud.garmin_record import SOURCE
from telehealth_cloud.risk.distribution import DistributionForecaster
from telehealth_cloud.risk.forecast import load_forecaster
from telehealth_cloud.risk.predict import describe, plan_forecasts, predict, write_forecasts

from .test_risk_predict import START, authorize, put_series

FIXTURE = Path(__file__).parent / "fixtures" / "risk_distribution_model.json"
SHORT_WINDOWS = {"baseline_days": 10, "min_baseline_days": 5, "behavior_days": 10, "min_behavior_days": 5}
SCALES = {"steps": 1000.0, "sleep_hours": 1.0, "stress": 10.0}
DAYS = 45
AS_OF = START.date() + timedelta(days=DAYS - 1)  # the last day of the series
USER = "4aacafe82427c251df9c9592d0c06768"


def artifact(**changes) -> dict:
    """The synthetic model file of the engine's tests, read with the windows these short synthetic series allow."""
    loaded = json.loads(FIXTURE.read_text())
    loaded["feature_params"] = {"spec": SHORT_WINDOWS, "behavior_scales": SCALES}
    return {**loaded, **changes}


def forecaster(**changes) -> DistributionForecaster:
    return DistributionForecaster.from_artifact(artifact(**changes))


def stored(conn: psycopg.Connection) -> list[tuple]:
    return conn.execute(
        "SELECT origin_date, baseline_bpm, rhr_offset, probabilities, expected_rhr, p10_rhr, p90_rhr, \"references\","
        " contributions, expected_reference, expected_shift, personal_days, model_id, model_version, feature_set"
        " FROM risk_distribution ORDER BY model_id, origin_date"
    ).fetchall()


def test_every_attributed_origin_day_is_stored_as_one_row_with_its_distribution_and_its_explanation(wearable_db):
    authorize(wearable_db)
    put_series(wearable_db, days=DAYS)

    report = predict(wearable_db, forecaster(), as_of=AS_OF, days=3)

    assert (report.users, report.forecast, report.skipped, report.rows) == (1, 3, 0, 3)  # one row a day, not one a threshold
    rows = stored(wearable_db)
    assert [str(row[0]) for row in rows] == ["2027-02-12", "2027-02-13", "2027-02-14"]
    for _, baseline, offset, probabilities, expected, p10, p90, references, contributions, expected_ref, shift, personal_days, *_ in rows:
        assert (baseline, offset) == (60.0, 60)  # RHR is 60 every day; the class of `k` is `60 + k` bpm
        assert len(probabilities) == 20 and sum(probabilities) == pytest.approx(1.0)
        assert expected == pytest.approx(sum(p * (offset + i - 10) for i, p in enumerate(probabilities)))
        assert p10 <= p90
        assert set(references) == {"population", "personal"} and references["personal"] is not None
        assert personal_days == 28
        groups = set(contributions["population"])
        assert groups == {"today", "previous", "variability", "weekday", "sleep", "steps", "stress"}
        # the groups explain the whole difference from the usual, class by class and in bpm
        for i, probability in enumerate(probabilities):
            parts = sum(contributions["population"][group][i] for group in groups)
            assert parts == pytest.approx(probability - references["population"][i], abs=1e-9)
        assert sum(shift["population"].values()) == pytest.approx(expected - expected_ref["population"], abs=1e-9)
    assert {row[-3:] for row in rows} == {("lgbm-d1-synthetic", "synthetic", "sg-v1")}


def test_the_reader_sees_the_distribution_by_participant_and_never_the_model_input(wearable_db):
    authorize(wearable_db)
    put_series(wearable_db, days=DAYS)
    predict(wearable_db, forecaster(), as_of=AS_OF, days=2)

    columns = [c.name for c in wearable_db.execute("SELECT * FROM risk_distribution_attributed LIMIT 0").description]
    assert "participant_id" in columns and "deployment_id" in columns
    assert not {"source", "source_user_id", "features", "origin_start_time", "origin_duration_s"} & set(columns)
    assert wearable_db.execute("SELECT DISTINCT participant_id, deployment_id FROM risk_distribution_attributed").fetchall() == [("p1", "dep-1")]
    assert wearable_db.execute("SELECT count(*) FROM risk_distribution_attributed").fetchone() == (2,)


def test_the_personal_reference_uses_the_days_there_are_and_is_missing_only_without_any(wearable_db):
    authorize(wearable_db)
    put_series(wearable_db, days=12)  # the first day with a baseline is day 4: 7 usable days before the last origin

    predict(wearable_db, forecaster(), as_of=START.date() + timedelta(days=11), days=1)

    (references, contributions, expected_reference, shift, personal_days), = wearable_db.execute(
        'SELECT "references", contributions, expected_reference, expected_shift, personal_days FROM risk_distribution'
    ).fetchall()
    assert 1 <= personal_days < 14  # a short history is enough: what there is is used
    assert references["personal"] is not None and contributions["personal"] is not None
    assert expected_reference["personal"] is not None and shift["personal"] is not None

    wearable_db.execute("DELETE FROM risk_distribution")
    predict(wearable_db, forecaster(), as_of=START.date() + timedelta(days=4), days=1)  # the first day with a baseline

    (references, contributions, expected_reference, shift, personal_days), = wearable_db.execute(
        'SELECT "references", contributions, expected_reference, expected_shift, personal_days FROM risk_distribution'
    ).fetchall()
    assert personal_days == 0 and references["personal"] is None and contributions["personal"] is None
    assert expected_reference["personal"] is None and shift["personal"] is None
    assert references["population"] is not None


def test_running_again_replaces_the_rows_and_another_model_keeps_its_own(wearable_db):
    authorize(wearable_db)
    put_series(wearable_db, days=DAYS)

    predict(wearable_db, forecaster(), as_of=AS_OF, days=2)
    predict(wearable_db, forecaster(model_version="second"), as_of=AS_OF, days=2)
    predict(wearable_db, forecaster(model_id="other"), as_of=AS_OF, days=2)

    assert [(row[12], row[13]) for row in stored(wearable_db)] == [
        ("lgbm-d1-synthetic", "second"), ("lgbm-d1-synthetic", "second"), ("other", "synthetic"), ("other", "synthetic")
    ]


def test_a_participant_who_leaves_takes_the_distributions_with_them(wearable_db):
    authorize(wearable_db)
    put_series(wearable_db, days=DAYS)
    planned, _ = plan_forecasts(wearable_db, forecaster(), as_of=AS_OF, days=2)
    with wearable_db.transaction():
        store.delete_users(wearable_db, SOURCE, [USER])  # deleted between reading and writing

    assert write_forecasts(wearable_db, forecaster(), planned) == 0  # no period to attach the rows to
    assert wearable_db.execute("SELECT count(*) FROM risk_distribution").fetchone() == (0,)

    authorize(wearable_db)
    put_series(wearable_db, days=DAYS)
    predict(wearable_db, forecaster(), as_of=AS_OF, days=2)
    with wearable_db.transaction():
        store.delete_users(wearable_db, SOURCE, [USER])
    assert wearable_db.execute("SELECT count(*) FROM risk_distribution").fetchone() == (0,)


def test_loading_a_forecaster_reads_a_v2_file_and_refuses_any_other_schema(tmp_path: Path):
    v2, other = tmp_path / "v2.json", tmp_path / "other.json"
    v2.write_text(json.dumps(artifact()))
    other.write_text(json.dumps({**artifact(), "schema": "other-model"}))

    loaded = load_forecaster(v2)
    assert isinstance(loaded, DistributionForecaster) and loaded.model_id == "lgbm-d1-synthetic"
    with pytest.raises(ValueError, match="not a risk-model.v2 model file"):
        load_forecaster(other)
    with pytest.raises(ValueError, match="cannot read the model file"):
        load_forecaster(tmp_path / "missing.json")


def test_a_short_history_forecasts_only_when_asked_and_the_rows_say_how_short(wearable_db):
    authorize(wearable_db)
    put_series(wearable_db, days=6)
    last = START.date() + timedelta(days=5)
    strict = DistributionForecaster.from_artifact({**artifact(), "feature_params": {"spec": {**SHORT_WINDOWS, "min_baseline_days": 8}, "behavior_scales": SCALES}})
    relaxed = DistributionForecaster.from_artifact(
        {**artifact(), "feature_params": {"spec": {**SHORT_WINDOWS, "min_baseline_days": 8}, "behavior_scales": SCALES}}, min_history_days=3
    )

    assert predict(wearable_db, strict, as_of=last, days=1).rows == 0
    report = predict(wearable_db, relaxed, as_of=last, days=1)

    assert (report.forecast, report.short, report.rows) == (1, 1, 1)
    assert wearable_db.execute("SELECT history_days, trained_history_days FROM risk_distribution").fetchall() == [(6, 8)]
    assert "fewer days of history" in describe(report)


def test_the_command_forecasts_from_a_model_file_and_names_what_is_wrong_with_one_it_cannot_use(
    wearable_db, database_url, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
):
    authorize(wearable_db)
    put_series(wearable_db, days=DAYS)
    path = tmp_path / "model.json"
    path.write_text(json.dumps(artifact()))
    monkeypatch.delenv("TELEHEALTH_RISK_MODEL_FILE", raising=False)
    base = ["--database-url", database_url, "wearable", "predict"]

    assert main([*base, "--model", str(path), "--as-of", AS_OF.isoformat(), "--days", "3"]) == 0
    printed = capsys.readouterr().out
    assert "origin days forecast 3" in printed and "rows written 3" in printed
    assert wearable_db.execute("SELECT count(*) FROM risk_distribution").fetchone() == (3,)

    monkeypatch.setenv("TELEHEALTH_RISK_MODEL_FILE", str(path))  # the scheduled task names the file this way
    assert main([*base, "--as-of", AS_OF.isoformat(), "--days", "1"]) == 0
    assert "rows written 1" in capsys.readouterr().out
    monkeypatch.delenv("TELEHEALTH_RISK_MODEL_FILE")

    assert main([*base, "--model", str(tmp_path / "missing.json")]) == 1
    assert "cannot read the model file" in capsys.readouterr().err
    assert main(base) == 1
    assert "no model file" in capsys.readouterr().err
    assert main([*base, "--model", str(path), "--min-history-days", "5"]) == 1  # not a relaxation of what it was trained on
    assert "minimum history" in capsys.readouterr().err
    path.write_text(json.dumps({**artifact(), "schema": "other-model"}))
    assert main([*base, "--model", str(path)]) == 1
    assert "not a risk-model.v2 model file" in capsys.readouterr().err
    path.write_text("{not json")
    assert main([*base, "--model", str(path)]) == 1
    assert "is not JSON" in capsys.readouterr().err
