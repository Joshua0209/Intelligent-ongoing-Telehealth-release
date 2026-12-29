"""Ingest authorisation: what a verified certificate may send (cloud-design.md section 3)."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from fastapi.testclient import TestClient

from telehealth_cloud.app import create_app
from telehealth_cloud.authz import Authorizer
from telehealth_cloud.batch import Rejection
from telehealth_cloud.config import Settings
from telehealth_cloud.db import open_pool
from telehealth_cloud.fake_pi import make_batch, make_sample
from telehealth_cloud.identity import SERIAL_HEADER, SUBJECT_HEADER, ClientCertificate

from .conftest import CERT_SERIAL, REPORTER, identity_headers

T0 = datetime(2026, 12, 8, 6, 0, 0, tzinfo=UTC)
NOW = T0 + timedelta(hours=1)
PATH = "/v1/telemetry/batches"
TTL = 60.0
BACKFILL = timedelta(hours=2)


class Time:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def stopwatch() -> Time:
    return Time()


@pytest.fixture
def client(database_url, control_database_url, db, control, stopwatch) -> Iterator[TestClient]:
    settings = Settings(
        database_url=database_url,
        control_database_url=control_database_url,
        auth_cache_ttl_s=TTL,
        backfill_window_s=BACKFILL.total_seconds(),
    )
    with TestClient(create_app(settings, clock=lambda: NOW), headers=identity_headers()) as test_client:
        pool = open_pool(control_database_url, settings)
        # the same service, with a clock the test moves
        test_client.app.state.authorizer = Authorizer(pool, settings, monotonic=stopwatch)
        yield test_client
        pool.close()


def body(
    device: str = "uno-1",
    deployment: str = "dep-1",
    seqs: range = range(3),
    batch_id: str = "b1",
    stamped: bool = True,
    start: datetime = T0,
) -> bytes:
    records = [make_sample("s1", seq, start + timedelta(seconds=5 * seq) if stamped else None) for seq in seqs]
    return make_batch(device, deployment, batch_id, NOW - timedelta(minutes=1), records)


def stored(db: psycopg.Connection) -> int:
    return db.execute("SELECT count(*) FROM batch_receipt").fetchone()[0]


def test_a_request_without_a_forwarded_certificate_is_401_before_its_body_is_read(client: TestClient, db):
    nothing = {SERIAL_HEADER: "", SUBJECT_HEADER: ""}
    reply = client.post(PATH, content=b"x" * (2 << 20), headers=nothing)  # larger than the body limit: 413 if it were read
    assert (reply.status_code, reply.json()["reason"]) == (401, "client_certificate_required")
    assert stored(db) == 0


@pytest.mark.parametrize("serial,subject", [("not-hex", "CN=rp-1"), (CERT_SERIAL, "O=no-common-name"), (CERT_SERIAL, "CN=a,CN=b")])
def test_forwarded_certificate_facts_that_cannot_be_read_are_401(client: TestClient, serial: str, subject: str):
    reply = client.post(PATH, content=body(), headers={SERIAL_HEADER: serial, SUBJECT_HEADER: subject})
    assert (reply.status_code, reply.json()["reason"]) == (401, "client_certificate_invalid")


def test_a_serial_in_any_notation_finds_the_same_certificate(client: TestClient):
    for serial in ("A1B2C3", "a1b2c3", "00A1B2C3"):
        assert client.post(PATH, content=body(batch_id=f"b-{serial}"), headers=identity_headers(serial)).status_code == 200


def test_a_certificate_the_registry_never_recorded_is_403(client: TestClient, db):
    reply = client.post(PATH, content=body(), headers=identity_headers("deadbeef"))
    assert (reply.status_code, reply.json()["reason"]) == (403, "certificate_unknown")
    assert stored(db) == 0


def test_a_certificate_naming_another_reporter_is_403(client: TestClient, db, control: psycopg.Connection):
    control.execute("INSERT INTO reporter (reporter_id, tenant_id, status) VALUES ('rp-2', 't1', 'active')")
    reply = client.post(PATH, content=body(), headers=identity_headers(CERT_SERIAL, "rp-2"))
    assert (reply.status_code, reply.json()["reason"]) == (403, "certificate_subject_mismatch")


def test_an_expired_certificate_is_403_even_if_the_terminator_let_it_through(client: TestClient, control: psycopg.Connection, db):
    control.execute("UPDATE reporter_certificate SET not_after = %s", (NOW - timedelta(seconds=1),))
    reply = client.post(PATH, content=body())
    assert (reply.status_code, reply.json()["reason"]) == (403, "certificate_expired")
    assert stored(db) == 0


@pytest.mark.parametrize("status", ["pending", "disabled"])
def test_a_reporter_that_is_not_active_is_403(client: TestClient, control: psycopg.Connection, db, status: str):
    control.execute("UPDATE reporter SET status = %s", (status,))
    reply = client.post(PATH, content=body())
    assert (reply.status_code, reply.json()["reason"]) == (403, "reporter_not_active")
    assert stored(db) == 0


def test_revocation_takes_effect_when_the_cached_answer_expires(client: TestClient, control: psycopg.Connection, stopwatch: Time, db):
    assert client.post(PATH, content=body(batch_id="b1")).status_code == 200
    control.execute("UPDATE reporter SET status = 'disabled'")

    stopwatch.now += TTL - 1
    assert client.post(PATH, content=body(batch_id="b2")).status_code == 200  # still inside the cache window
    stopwatch.now += 2
    reply = client.post(PATH, content=body(batch_id="b3"))
    assert (reply.status_code, reply.json()["reason"]) == (403, "reporter_not_active")
    assert stored(db) == 2


def test_a_slow_read_from_before_a_revocation_does_not_outlive_the_cache_period(
    client: TestClient, control: psycopg.Connection, stopwatch: Time, monkeypatch: pytest.MonkeyPatch
):
    authorizer = client.app.state.authorizer
    read = authorizer._load

    def slow(serial: str):
        grant = read(serial)  # the registry still says active
        control.execute("UPDATE reporter SET status = 'disabled'")  # revoked while the answer is on its way back
        stopwatch.now += 50  # the control store took 50 s to answer
        return grant

    monkeypatch.setattr(authorizer, "_load", slow)
    assert client.post(PATH, content=body(batch_id="b1")).status_code == 200  # this request used the answer it waited for
    monkeypatch.setattr(authorizer, "_load", read)

    stopwatch.now += 11  # 61 s after the read began, only 11 s after it returned
    reply = client.post(PATH, content=body(batch_id="b2"))
    assert (reply.status_code, reply.json()["reason"]) == (403, "reporter_not_active")


def test_an_older_read_that_returns_late_does_not_replace_a_newer_answer(
    client: TestClient, control: psycopg.Connection, stopwatch: Time, monkeypatch: pytest.MonkeyPatch
):
    authorizer = client.app.state.authorizer
    read = authorizer._load
    reads: list[str] = []

    def racing(serial: str):
        reads.append(serial)
        grant = read(serial)
        if len(reads) == 1:  # the first read is slow: the reporter is disabled and a second request reads that meanwhile
            control.execute("UPDATE reporter SET status = 'disabled'")
            stopwatch.now += 5
            with pytest.raises(Rejection):
                authorizer.grant_for(ClientCertificate(CERT_SERIAL, REPORTER), NOW)
        return grant

    monkeypatch.setattr(authorizer, "_load", racing)
    assert client.post(PATH, content=body(batch_id="b1")).status_code == 200  # served from the old read
    stopwatch.now += 1
    reply = client.post(PATH, content=body(batch_id="b2"))
    assert (reply.status_code, reply.json()["reason"]) == (403, "reporter_not_active")
    assert len(reads) == 2


@pytest.mark.parametrize("device,deployment", [("uno-2", "dep-1"), ("uno-1", "dep-2"), ("uno-018", "dep-1")])
def test_a_device_or_deployment_the_reporter_is_not_assigned_is_403(client: TestClient, db, device: str, deployment: str):
    reply = client.post(PATH, content=body(device, deployment))
    assert (reply.status_code, reply.json()["reason"]) == (403, "not_assigned")
    assert stored(db) == 0


def test_a_backlog_from_an_ended_assignment_is_accepted_but_nothing_after_it(client: TestClient, control: psycopg.Connection, db):
    control.execute("UPDATE assignment SET valid_to = %s WHERE device_id = 'uno-1'", (T0 + timedelta(minutes=1),))

    assert client.post(PATH, content=body(seqs=range(0, 12), batch_id="old")).status_code == 200  # 0 s .. 55 s
    late = client.post(PATH, content=body(seqs=range(11, 14), batch_id="straddles"))  # reaches 65 s
    assert (late.status_code, late.json()["reason"]) == (403, "outside_assignment")
    unstamped = client.post(PATH, content=body(seqs=range(3), batch_id="no-clock", stamped=False))  # timed by now
    assert (unstamped.status_code, unstamped.json()["reason"]) == (403, "outside_assignment")
    assert stored(db) == 1


@pytest.mark.parametrize(
    "ended_ago,status,reason", [(BACKFILL - timedelta(seconds=1), 200, None), (BACKFILL, 403, "backfill_expired"), (BACKFILL * 4, 403, "backfill_expired")]
)
def test_a_backlog_is_accepted_for_the_backfill_window_after_its_assignment_ended_and_not_after(
    client: TestClient, control: psycopg.Connection, db, ended_ago: timedelta, status: int, reason: str | None
):
    ended = NOW - ended_ago
    control.execute("UPDATE assignment SET valid_to = %s WHERE device_id = 'uno-1'", (ended,))
    reply = client.post(PATH, content=body(start=ended - timedelta(minutes=10)))  # records made during the assignment
    assert (reply.status_code, reply.json().get("reason")) == (status, reason)
    assert stored(db) == (1 if status == 200 else 0)


def test_an_assignment_that_ends_in_the_far_future_still_accepts_its_records(client: TestClient, control: psycopg.Connection, db):
    control.execute("UPDATE assignment SET valid_to = %s WHERE device_id = 'uno-1'", (datetime(9999, 12, 31, 23, 59, tzinfo=UTC),))
    assert client.post(PATH, content=body()).status_code == 200  # `end + window` would overflow here
    assert stored(db) == 1


def test_a_record_before_the_assignment_began_is_403(client: TestClient, control: psycopg.Connection, db):
    control.execute("UPDATE assignment SET valid_from = %s WHERE device_id = 'uno-1'", (T0 + timedelta(seconds=7),))
    reply = client.post(PATH, content=body(seqs=range(3)))  # seq 0 is at 0 s
    assert (reply.status_code, reply.json()["reason"]) == (403, "outside_assignment")
    assert stored(db) == 0


def test_with_the_control_store_down_a_cached_answer_serves_until_it_expires_then_503(
    client: TestClient, stopwatch: Time, monkeypatch, db
):
    assert client.post(PATH, content=body(batch_id="b1")).status_code == 200

    def down(_serial: str) -> None:
        raise psycopg.OperationalError("control store unreachable")

    monkeypatch.setattr(client.app.state.authorizer, "_load", down)
    stopwatch.now += TTL - 1
    assert client.post(PATH, content=body(batch_id="b2")).status_code == 200  # permissions unchanged, still known
    stopwatch.now += 2
    refused = client.post(PATH, content=body(batch_id="b3"))
    assert refused.status_code == 503 and refused.headers["Retry-After"] == "5"
    assert refused.json()["reason"] == "database_unavailable"
    assert stored(db) == 2
