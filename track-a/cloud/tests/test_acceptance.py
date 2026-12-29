"""M2C acceptance (cloud-design.md section 12): abort Ingest around the commit, and resend one batch concurrently.

The service runs as a real process and is killed with `os._exit` at the chosen point; the client is the fake Pi.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import psycopg
import pytest

from telehealth_cloud.fake_pi import DeliveryError, Response, deliver, make_batch, make_sample, post

from .conftest import identity_headers

SERVER = Path(__file__).with_name("serve_under_test.py")
SAMPLES = 6
# The service is reached directly here, so the test sends what the TLS terminator would forward.
HEADERS = identity_headers()


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@contextmanager
def running(database_url: str, control_database_url: str, port: int, fault: str = "none") -> Iterator[subprocess.Popen]:
    process = subprocess.Popen(
        [sys.executable, str(SERVER), "--port", str(port), "--fault", fault],
        env={**os.environ, "TELEHEALTH_DATABASE_URL": database_url, "TELEHEALTH_CONTROL_DATABASE_URL": control_database_url},
    )
    try:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                    break
            except OSError:
                assert process.poll() is None, "service exited during startup"
                time.sleep(0.1)
        else:
            pytest.fail("service did not start")
        yield process
    finally:
        process.kill()
        process.wait(10)


def frozen_batch(batch_id: str = "batch-001", temp_c: float = 28.0) -> bytes:
    now = datetime.now(UTC)
    records = [make_sample("stream-1", seq, now - timedelta(seconds=60 - seq), temp_c=temp_c) for seq in range(SAMPLES)]
    return make_batch("uno-1", "dep-1", batch_id, now, records)


def rows(db: psycopg.Connection) -> tuple[int, int]:
    points = db.execute("SELECT count(*) FROM telemetry_point").fetchone()[0]
    receipts = db.execute("SELECT count(*) FROM batch_receipt").fetchone()[0]
    return points, receipts


def test_aborting_ingest_before_the_commit_acknowledges_nothing_and_the_resend_is_accepted(database_url, control_database_url, db, control):
    body = frozen_batch()
    port = free_port()
    with running(database_url, control_database_url, port, "before_commit") as dying:
        with pytest.raises(OSError):
            post(f"http://127.0.0.1:{port}", body, headers=HEADERS)
        assert dying.wait(10) == 70
    assert rows(db) == (0, 0)  # the transaction died with the process: no receipt, no partial records

    with running(database_url, control_database_url, port):
        receipt = deliver(f"http://127.0.0.1:{port}", body, sleep=lambda _: None, headers=HEADERS)
    assert receipt.status == 200
    assert rows(db) == (SAMPLES * 6, 1)
    assert db.execute("SELECT count(*) FROM rule_outbox").fetchone() == (1,)


def test_aborting_ingest_after_the_commit_and_resending_returns_the_same_receipt_without_duplicates(database_url, control_database_url, db, control):
    body = frozen_batch()
    port = free_port()
    with running(database_url, control_database_url, port, "after_commit") as dying:
        with pytest.raises(OSError):
            post(f"http://127.0.0.1:{port}", body, headers=HEADERS)  # the Pi never learns the outcome
        assert dying.wait(10) == 70
    assert rows(db) == (SAMPLES * 6, 1)  # committed before the process died
    committed_at = db.execute("SELECT accepted_at FROM batch_receipt").fetchone()[0]

    with running(database_url, control_database_url, port):
        receipt = deliver(f"http://127.0.0.1:{port}", body, sleep=lambda _: None, headers=HEADERS)
    assert receipt.body["accepted_at"] == committed_at.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    assert rows(db) == (SAMPLES * 6, 1)
    assert db.execute("SELECT sample_count FROM stream_watermark").fetchone() == (SAMPLES,)


def send_together(url: str, bodies: list[bytes]) -> list[Response]:
    barrier = threading.Barrier(len(bodies))
    replies: list[Response | None] = [None] * len(bodies)

    def run(slot: int) -> None:
        barrier.wait()
        replies[slot] = post(url, bodies[slot], headers=HEADERS)

    threads = [threading.Thread(target=run, args=(slot,)) for slot in range(len(bodies))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert all(reply is not None for reply in replies)
    return replies  # type: ignore[return-value]


def test_concurrent_resends_of_one_batch_all_get_one_receipt_and_one_copy(database_url, control_database_url, db, control):
    body = frozen_batch()
    port = free_port()
    with running(database_url, control_database_url, port):
        replies = send_together(f"http://127.0.0.1:{port}", [body] * 12)
    assert {reply.status for reply in replies} == {200}
    assert len({reply.body["accepted_at"] for reply in replies}) == 1
    assert rows(db) == (SAMPLES * 6, 1)
    assert db.execute("SELECT sample_count FROM stream_watermark").fetchone() == (SAMPLES,)


def test_concurrent_sends_of_one_batch_id_with_different_content_accept_exactly_one(database_url, control_database_url, db, control):
    bodies = [frozen_batch(temp_c=20.0 + n) for n in range(8)]
    port = free_port()
    with running(database_url, control_database_url, port):
        replies = send_together(f"http://127.0.0.1:{port}", bodies)
    assert sorted(reply.status for reply in replies) == [200] + [409] * 7
    assert {r.body["reason"] for r in replies if r.status == 409} == {"digest_conflict"}
    assert rows(db) == (SAMPLES * 6, 1)
    winner = next(body for body, reply in zip(bodies, replies) if reply.status == 200)
    # the stored content is the winner's, not a mixture
    stored = {row[0] for row in db.execute("SELECT value FROM telemetry_point WHERE metric_id = 'temp_c'")}
    assert stored == {json.loads(winner)["records"][0]["metrics"]["temp_c"]["value"]}


def test_the_client_does_not_retry_a_conflict(database_url, control_database_url, db, control):
    port = free_port()
    with running(database_url, control_database_url, port):
        url = f"http://127.0.0.1:{port}"
        deliver(url, frozen_batch(), sleep=lambda _: None, headers=HEADERS)
        with pytest.raises(DeliveryError) as caught:
            deliver(url, frozen_batch(temp_c=1.0), sleep=lambda _: pytest.fail("retried a 409"), headers=HEADERS)
    assert caught.value.response is not None and caught.value.response.status == 409
