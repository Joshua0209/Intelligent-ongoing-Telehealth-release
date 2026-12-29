"""Reading a forecast model file, from a local path or from the private bucket.

A model file is derived from the data it was trained on, so it is restricted like that data: it is handed to the task
at run time and is never committed. The scheduled task in AWS reads it from a private bucket (`s3://bucket/key`,
deploy/aws/risk.tf); anywhere else it is a path. `load_artifact` returns the parsed JSON and checks nothing about its
schema; `load_forecaster` builds the forecaster of a `risk-model.v2` file, which checks what it reads (a file of
another schema is refused). No error here quotes the file's content.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import boto3
from botocore.exceptions import ClientError

from telehealth_cloud.risk.distribution import DistributionForecaster


def load_forecaster(location: str | os.PathLike[str], *, min_history_days: int | None = None) -> DistributionForecaster:
    """The forecaster of a `risk-model.v2` file, a path or `s3://bucket/key`."""
    return DistributionForecaster.from_artifact(load_artifact(location), min_history_days=min_history_days)


def load_artifact(location: str | os.PathLike[str]) -> Any:
    """The parsed JSON of a model file, a path or `s3://bucket/key`."""
    location = os.fspath(location)
    try:
        text = _read(location).decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError(f"the model file {location} is not UTF-8 text") from None
    try:
        return json.loads(text)
    except json.JSONDecodeError as error:
        raise ValueError(f"the model file {location} is not JSON (line {error.lineno}, column {error.colno})") from None


def _read(location: str) -> bytes:
    if location.startswith("s3://"):
        bucket, _, key = location.removeprefix("s3://").partition("/")
        if not bucket or not key:
            raise ValueError(f"the model location {location} names no object: s3://bucket/key")
        try:
            return boto3.client("s3").get_object(Bucket=bucket, Key=key)["Body"].read()
        except ClientError as error:
            raise ValueError(f"cannot read the model file {location}: {error.response['Error'].get('Code')}") from None
    try:
        return Path(location).read_bytes()
    except OSError as error:
        raise ValueError(f"cannot read the model file {location}: {error.strerror}") from None
