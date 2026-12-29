"""Reading a model file: from a path or from the bucket, and what is said when it cannot be read."""

from __future__ import annotations

import json

import boto3
import pytest

from telehealth_cloud.risk.forecast import load_artifact

ARTIFACT = {"schema": "anything", "payload": {"x": [1, 2, 3]}}


def make_bucket() -> None:
    boto3.client("s3", region_name="ap-southeast-2").create_bucket(
        Bucket="risk-model", CreateBucketConfiguration={"LocationConstraint": "ap-southeast-2"}
    )


def test_the_scheduled_task_reads_its_model_file_from_the_bucket_as_it_would_from_a_path(aws, tmp_path):
    make_bucket()
    boto3.client("s3").put_object(Bucket="risk-model", Key="risk_model.json", Body=json.dumps(ARTIFACT).encode())
    (tmp_path / "risk_model.json").write_text(json.dumps(ARTIFACT))

    assert load_artifact("s3://risk-model/risk_model.json") == load_artifact(tmp_path / "risk_model.json") == ARTIFACT


@pytest.mark.parametrize(
    ("location", "message"),
    [
        ("s3://risk-model/missing.json", "cannot read the model file s3://risk-model/missing.json: NoSuchKey"),
        ("s3://risk-model/", "names no object"),
    ],
)
def test_a_model_location_in_the_bucket_that_holds_no_model_file_is_refused(aws, location, message):
    make_bucket()
    with pytest.raises(ValueError, match=message):
        load_artifact(location)


def test_a_file_that_is_not_json_is_refused_without_quoting_it(tmp_path):
    (tmp_path / "bad.json").write_text('{"secret": ')
    (tmp_path / "binary.json").write_bytes(b"\xff\xfe")

    with pytest.raises(ValueError, match=r"is not JSON \(line 1, column 12\)") as error:
        load_artifact(tmp_path / "bad.json")
    assert "secret" not in str(error.value)
    with pytest.raises(ValueError, match="not UTF-8 text"):
        load_artifact(tmp_path / "binary.json")
    with pytest.raises(ValueError, match="cannot read the model file"):
        load_artifact(tmp_path / "missing.json")
