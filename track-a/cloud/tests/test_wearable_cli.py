from __future__ import annotations

import json

import boto3
import pytest

from telehealth_cloud.cli import main
from telehealth_cloud.garmin_record import raw_key
from telehealth_cloud.garmin_registry import LinkRegistry, hash_code

from .garmin_support import USER, daily

BUCKET = "raw-bucket"


@pytest.fixture
def env(wearable_table, monkeypatch: pytest.MonkeyPatch) -> LinkRegistry:
    boto3.client("s3").create_bucket(Bucket=BUCKET, CreateBucketConfiguration={"LocationConstraint": "ap-southeast-2"})
    monkeypatch.setenv("TELEHEALTH_WEARABLE_TABLE", wearable_table.name)
    monkeypatch.setenv("TELEHEALTH_WEARABLE_BUCKET", BUCKET)
    return LinkRegistry(wearable_table)


def test_an_issued_code_enrolls_a_garmin_user_for_that_participant(env: LinkRegistry, capsys: pytest.CaptureFixture[str]):
    assert main(["wearable", "issue-code", "--participant", "p-07", "--deployment", "dep-1"]) == 0

    printed = dict(line.split(": ", 1) for line in capsys.readouterr().out.splitlines() if ": " in line)
    period, created = env.enroll(USER, hash_code(printed["enrollment_code"]))
    assert created and (period.participant_id, period.deployment_id) == ("p-07", "dep-1")


def test_load_reports_what_it_did_and_exits_zero_when_every_record_was_used(
    env: LinkRegistry, wearable_db, database_url: str, capsys: pytest.CaptureFixture[str]
):
    env.enroll(USER, hash_code(env.issue_code("p1", "dep-1", 3600)))
    boto3.client("s3").put_object(
        Bucket=BUCKET,
        Key=raw_key(USER, "dailies", "20270115T080000000000Z", "a" * 32),
        Body=json.dumps({"dailies": [daily(start=int(env._clock()) + 10)]}).encode(),
    )

    code = main(["--database-url", database_url, "wearable", "load"])

    assert code == 0
    assert "loaded 1" in capsys.readouterr().out
    assert wearable_db.execute("SELECT count(*) FROM wearable_summary").fetchone() == (1,)


def test_withdrawing_needs_an_explicit_choice_about_the_data(env: LinkRegistry, capsys: pytest.CaptureFixture[str]):
    with pytest.raises(SystemExit) as refused:
        main(["wearable", "withdraw", "--participant", "p1"])

    error = capsys.readouterr().err
    assert refused.value.code == 2
    assert "--delete-data" in error and "--keep-data" in error


def test_a_missing_setting_is_named(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    monkeypatch.delenv("TELEHEALTH_WEARABLE_TABLE", raising=False)

    assert main(["wearable", "issue-code", "--participant", "p1", "--deployment", "d1"]) == 1
    assert "TELEHEALTH_WEARABLE_TABLE" in capsys.readouterr().err


def test_load_exits_nonzero_when_a_record_could_not_be_used(env: LinkRegistry, wearable_db, database_url: str):
    env.enroll(USER, hash_code(env.issue_code("p1", "dep-1", 3600)))
    broken = daily(start=int(env._clock()) + 10) | {"timeOffsetHeartRateSamples": {"soon": 70}}
    boto3.client("s3").put_object(
        Bucket=BUCKET,
        Key=raw_key(USER, "dailies", "20270115T080000000000Z", "b" * 32),
        Body=json.dumps({"dailies": [broken]}).encode(),
    )

    assert main(["--database-url", database_url, "wearable", "load"]) == 1
