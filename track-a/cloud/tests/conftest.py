from __future__ import annotations

import os
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import boto3
import psycopg
import pytest
from moto import mock_aws
from psycopg.conninfo import make_conninfo

from telehealth_cloud.db import CONTROL_MIGRATIONS, migrate
from telehealth_cloud.identity import SERIAL_HEADER, SUBJECT_HEADER

FIXTURES = Path(__file__).parent / "fixtures"
# The contract example was created on this day; HTTP tests run the service with the clock set to it.
CONTRACT_NOW = datetime(2026, 11, 25, 7, 0, 0, tzinfo=UTC)

DATA_TABLES = (
    "telemetry_point, device_event, batch_receipt, batch_payload, latest_metric,"
    " stream_watermark, sample_context, rule_outbox, ingest_batch, telemetry_5m"
)


WEARABLE_TABLES = "wearable_sample, wearable_summary, wearable_conflict, wearable_loaded_object, wearable_link, risk_distribution"
CONTROL_TABLES = "reporter_certificate, claim, assignment, device, reporter, deployment, tenant"
REPORTER = "rp-1"
CERT_SERIAL = "a1b2c3"
REGISTERED_SINCE = datetime(2026, 11, 1, tzinfo=UTC)


def scratch_database(prefix: str, directory: str | None) -> Iterator[str]:
    """A scratch database on the server named by TELEHEALTH_TEST_DATABASE_URL, migrated once."""
    admin_url = os.environ.get("TELEHEALTH_TEST_DATABASE_URL")
    if not admin_url:
        message = "set TELEHEALTH_TEST_DATABASE_URL to a TimescaleDB server (see README)"
        if os.environ.get("CI"):
            pytest.fail(message)  # a skipped database test would pass silently in CI
        pytest.skip(message)
    name = f"telehealth_{prefix}_{os.getpid()}"
    with psycopg.connect(admin_url, autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{name}"')
    url = make_conninfo(admin_url, dbname=name)
    try:
        migrate(url, directory) if directory else migrate(url)
        yield url
    finally:
        with psycopg.connect(admin_url, autocommit=True) as admin:
            admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


@pytest.fixture(scope="session")
def database_url() -> Iterator[str]:
    yield from scratch_database("test", None)


@pytest.fixture(scope="session")
def control_database_url() -> Iterator[str]:
    yield from scratch_database("control", CONTROL_MIGRATIONS)


def identity_headers(serial: str = CERT_SERIAL, reporter: str = REPORTER) -> dict[str, str]:
    """What the TLS terminator forwards for a verified certificate (the ALB writes the serial in upper case)."""
    return {SERIAL_HEADER: serial.upper(), SUBJECT_HEADER: f"CN={reporter}"}


@pytest.fixture
def db(database_url: str) -> Iterator[psycopg.Connection]:
    """Autocommit connection for assertions; every test starts from empty data tables."""
    with psycopg.connect(database_url, autocommit=True) as conn:
        conn.execute(f"TRUNCATE {DATA_TABLES} RESTART IDENTITY")
        yield conn


@pytest.fixture
def control(control_database_url: str) -> Iterator[psycopg.Connection]:
    """Autocommit connection to a registry holding one active reporter with its certificate.

    rp-1 reports uno-1 for dep-1 and uno-018 for install-042, both since 2026-11-01 and still open."""
    with psycopg.connect(control_database_url, autocommit=True) as conn:
        conn.execute(f"TRUNCATE {CONTROL_TABLES} RESTART IDENTITY CASCADE")
        # Only the default configuration (installed by the migration) survives from test to test.
        conn.execute("DELETE FROM config_assignment WHERE scope <> 'default'")
        conn.execute("UPDATE config_assignment SET config_version = 'edge-default-v1' WHERE scope = 'default'")
        conn.execute("DELETE FROM desired_config WHERE config_version <> 'edge-default-v1'")
        conn.execute("INSERT INTO tenant VALUES ('t1', 'Tenant one')")
        conn.execute("INSERT INTO deployment VALUES ('dep-1', 't1', 'one'), ('dep-2', 't1', 'two'), ('install-042', 't1', 'home')")
        conn.execute("INSERT INTO device VALUES ('uno-1', 't1'), ('uno-2', 't1'), ('uno-018', 't1')")
        conn.execute("INSERT INTO reporter (reporter_id, tenant_id, status) VALUES (%s, 't1', 'active')", (REPORTER,))
        conn.execute(
            "INSERT INTO assignment (reporter_id, device_id, deployment_id, valid_from) VALUES"
            " (%(r)s, 'uno-1', 'dep-1', %(since)s), (%(r)s, 'uno-018', 'install-042', %(since)s)",
            {"r": REPORTER, "since": REGISTERED_SINCE},
        )
        conn.execute(
            "INSERT INTO reporter_certificate (serial, reporter_id, not_before, not_after, issued_at)"
            " VALUES (%s, %s, %s, %s, %s)",
            (CERT_SERIAL, REPORTER, REGISTERED_SINCE, datetime(2027, 6, 1, tzinfo=UTC), REGISTERED_SINCE),
        )
        yield conn


@pytest.fixture
def contract_bytes() -> bytes:
    return (FIXTURES / "contract_batch.json").read_bytes()


@pytest.fixture
def wearable_db(database_url: str) -> Iterator[psycopg.Connection]:
    """Autocommit connection to the telemetry database with empty wearable tables."""
    with psycopg.connect(database_url, autocommit=True) as conn:
        conn.execute(f"TRUNCATE {WEARABLE_TABLES}")
        yield conn


@pytest.fixture
def aws(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """In-memory DynamoDB, S3 and Secrets Manager: nothing reaches AWS."""
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"):
        monkeypatch.setenv(name, "test")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "ap-southeast-2")
    with mock_aws():
        yield


@pytest.fixture
def wearable_table(aws: None):
    """The authorization registry's table, shaped as deploy/garmin creates it."""
    table = boto3.resource("dynamodb").create_table(
        TableName="wearable_link",
        KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}, {"AttributeName": "sk", "KeyType": "RANGE"}],
        AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"}, {"AttributeName": "sk", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )
    return table
