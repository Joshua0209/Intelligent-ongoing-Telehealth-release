from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import closing
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from telehealth_edge import backfill, outbox
from telehealth_edge import store as store_module
from telehealth_edge.config import Settings
from telehealth_edge.ingest import Ingestor
from telehealth_edge.outbox import freeze_due
from telehealth_edge.store import Store
from telehealth_edge.uplink import Response, Uplink, post_batch

from .conftest import FakeClock, boot_line, rows, sample_line


@pytest.fixture
def bound(settings: Settings) -> Settings:
    return replace(settings, deployment_id="install-042", cloud_url="http://cloud.test")


@pytest.fixture
def collector(store: Store, bound: Settings, clock: FakeClock) -> Ingestor:
    ing = Ingestor(store, bound, clock, port="/dev/test-port")
    ing.start()
    ing.usb_attached()
    return ing


class Cloud:
    """Answers each POST with the next scripted reply and keeps every body it was sent."""

    def __init__(self, *replies: Response | Exception) -> None:
        self.replies = list(replies)
        self.bodies: list[bytes] = []

    def __call__(self, _url: str, body: bytes) -> Response:
        self.bodies.append(body)
        reply = self.replies.pop(0) if self.replies else Response(200, receipt(body))
        if isinstance(reply, Exception):
            raise reply
        return reply


def receipt(body: bytes, **changes: object) -> dict[str, object]:
    batch = json.loads(body)
    return {
        "status": "accepted",
        "device_id": batch["device_id"],
        "deployment_id": batch["deployment_id"],
        "batch_id": batch["batch_id"],
        "batch_digest": hashlib.sha256(body).hexdigest(),
        "record_count": len(batch["records"]),
        "accepted_at": "2026-12-08T12:00:01.000000Z",
        **changes,
    }


def uplink(store: Store, bound: Settings, clock: FakeClock, cloud: Cloud) -> Uplink:
    return Uplink(store, bound, clock, post=cloud, jitter=lambda: 0.0)


def feed(collector: Ingestor, clock: FakeClock, first: int, last: int) -> None:
    for seq in range(first, last + 1):
        clock.advance(5)
        collector.handle_line(sample_line(seq))


def outbox_count(store: Store) -> int:
    return rows(store, "SELECT COUNT(*) AS n FROM uplink_outbox")[0]["n"]


# -- queueing happens in the transaction that saves the record -------------------------------------


def test_every_saved_sample_and_event_is_queued_once(collector: Ingestor, store: Store, clock: FakeClock):
    collector.handle_line(boot_line())
    feed(collector, clock, 0, 1)

    queued = rows(store, "SELECT sample_row, event_row, deployment_id FROM uplink_outbox")
    assert {r["sample_row"] for r in queued if r["sample_row"]} == {r["id"] for r in rows(store, "SELECT id FROM samples")}
    assert {r["event_row"] for r in queued if r["event_row"]} == {r["id"] for r in rows(store, "SELECT id FROM events")}
    assert {r["deployment_id"] for r in queued} == {"install-042"}
    assert len(queued) == 2 + 3  # two samples; collector_start, usb_attached, device_boot


def test_a_sample_whose_queue_row_cannot_be_written_is_not_saved(collector: Ingestor, store: Store):
    collector.handle_line(boot_line())
    store.conn.execute(
        "CREATE TEMP TRIGGER no_queue BEFORE INSERT ON uplink_outbox WHEN NEW.sample_row IS NOT NULL"
        " BEGIN SELECT RAISE(ABORT, 'disk full'); END"
    )

    assert collector.handle_line(sample_line(0)) is False
    assert rows(store, "SELECT COUNT(*) AS n FROM samples")[0]["n"] == 0
    assert rows(store, "SELECT COUNT(*) AS n FROM raw_lines WHERE status = 'accepted'")[0]["n"] == 1  # the boot line only


def test_a_sample_that_cannot_be_saved_leaves_no_queue_row(collector: Ingestor, store: Store):
    collector.handle_line(boot_line())
    before = outbox_count(store)
    store.conn.execute(
        "CREATE TEMP TRIGGER no_sample BEFORE INSERT ON samples BEGIN SELECT RAISE(ABORT, 'disk full'); END"
    )

    assert collector.handle_line(sample_line(0)) is False
    assert outbox_count(store) == before


def test_without_a_deployment_nothing_is_queued(ingestor: Ingestor, store: Store, clock: FakeClock):
    ingestor.handle_line(boot_line())
    feed(ingestor, clock, 0, 2)
    assert outbox_count(store) == 0
    assert freeze_due(store, clock, 500) == 0


# -- freezing ------------------------------------------------------------------------------------


def test_freezing_splits_by_size_and_puts_each_record_in_one_batch(collector: Ingestor, store: Store, clock: FakeClock):
    collector.handle_line(boot_line())
    feed(collector, clock, 0, 3)  # 4 samples + 3 events = 7 records, at most 3 per batch

    assert freeze_due(store, clock, 3) == 3
    assert freeze_due(store, clock, 3) == 0  # nothing left unbatched

    batches = [json.loads(r["body"]) for r in rows(store, "SELECT body FROM uplink_batches ORDER BY batch_no")]
    assert [len(b["records"]) for b in batches] == [3, 3, 1]
    keys = [
        (r["stream_id"], r["seq"]) if r["kind"] == "sample" else r["event_id"]
        for b in batches
        for r in b["records"]
    ]
    assert len(keys) == len(set(keys)) == 7
    assert {b["deployment_id"] for b in batches} == {"install-042"}
    assert len({b["batch_id"] for b in batches}) == 3


def test_the_frozen_body_matches_the_contract_example(collector: Ingestor, store: Store, clock: FakeClock):
    collector.handle_line(boot_line(60000, "0.1.0", "dht22-ldr-r1"))
    clock.advance(60)
    collector.handle_line(sample_line(12, rh=None, light=0))
    freeze_due(store, clock, 500)

    batch = json.loads(rows(store, "SELECT body FROM uplink_batches")[0]["body"])
    sample = next(r for r in batch["records"] if r["kind"] == "sample")
    assert batch["schema"] == "envhealth.batch.v1" and batch["device_id"] == "uno-test"
    assert batch["batch_created_at"] == "2026-12-08T12:01:00Z"
    assert sample["stream_id"] == "serial-001" and sample["seq"] == 12
    assert sample["edge_received_at"] == "2026-12-08T12:01:00.000Z"
    assert sample["config_version"] == "sample-60s-v1" and sample["firmware_version"] == "0.1.0"
    assert sample["metrics"] == {
        "temp_c": {"value": 28.0, "quality": "valid"},
        "rh_pct": {"value": None, "quality": "missing"},
        "light_raw": {"value": 0, "quality": "valid"},
        "dust_raw": {"value": 312, "quality": "valid"},
        "co_raw": {"value": 300, "quality": "valid"},
        "sound_raw": {"value": 12, "quality": "valid"},
    }
    event = next(r for r in batch["records"] if r["event_type"] == "device_boot")
    assert event["time_quality"] == "synced" and event["detail"]["interval_ms"] == 60000


def test_dust_and_co_are_queued_with_their_quality(collector: Ingestor, store: Store, clock: FakeClock):
    collector.handle_line(boot_line())
    collector.handle_line(sample_line(0, dust=1024, co=None))
    freeze_due(store, clock, 500)

    batch = json.loads(rows(store, "SELECT body FROM uplink_batches")[0]["body"])
    sample = next(r for r in batch["records"] if r["kind"] == "sample")
    assert sample["metrics"]["dust_raw"] == {"value": 1024, "quality": "invalid"}
    assert sample["metrics"]["co_raw"] == {"value": None, "quality": "missing"}


def test_sound_is_queued_with_its_quality_and_omitted_when_not_reported(collector: Ingestor, store: Store, clock: FakeClock):
    collector.handle_line(boot_line())
    collector.handle_line(sample_line(0, sound=0))
    collector.handle_line(sample_line(1, sound=None))
    collector.handle_line(sample_line(2, sound=1024))
    collector.handle_line(sample_line(3, legacy_v4=True))
    freeze_due(store, clock, 500)

    batch = json.loads(rows(store, "SELECT body FROM uplink_batches")[0]["body"])
    samples = [r for r in batch["records"] if r["kind"] == "sample"]
    assert samples[0]["metrics"]["sound_raw"] == {"value": 0, "quality": "valid"}
    assert samples[1]["metrics"]["sound_raw"] == {"value": None, "quality": "missing"}
    assert samples[2]["metrics"]["sound_raw"] == {"value": 1024, "quality": "invalid"}
    # Firmware 0.4.0 never had the microphone: no `missing` for a sensor that was not there.
    assert "sound_raw" not in samples[3]["metrics"] and "co_raw" in samples[3]["metrics"]


def test_a_line_from_older_firmware_is_queued_without_dust_and_co(collector: Ingestor, store: Store, clock: FakeClock):
    collector.handle_line(boot_line(5000, "0.2.0", "dht22-ldr-r1"))
    collector.handle_line(sample_line(0, legacy=True))
    freeze_due(store, clock, 500)

    batch = json.loads(rows(store, "SELECT body FROM uplink_batches")[0]["body"])
    sample = next(r for r in batch["records"] if r["kind"] == "sample")
    # Sending `missing` would report a failed sensor on firmware that never had one.
    assert sorted(sample["metrics"]) == ["light_raw", "rh_pct", "temp_c"]


def test_a_stream_without_boot_metadata_is_sent_with_explicit_unknowns(collector: Ingestor, store: Store, clock: FakeClock):
    collector.handle_line(sample_line(0))  # no boot line: the stream has no firmware metadata
    freeze_due(store, clock, 500)

    batch = json.loads(rows(store, "SELECT body FROM uplink_batches")[0]["body"])
    sample = next(r for r in batch["records"] if r["kind"] == "sample")
    assert (sample["firmware_version"], sample["sensor_revision"], sample["config_version"]) == ("unknown",) * 3


def test_no_batch_is_frozen_while_the_clock_is_untrusted(collector: Ingestor, store: Store, clock: FakeClock):
    collector.handle_line(boot_line())
    feed(collector, clock, 0, 1)
    clock.set_synced(False)

    assert freeze_due(store, clock, 500) == 0
    assert outbox_count(store) == 5

    clock.set_synced(True)
    assert freeze_due(store, clock, 500) == 1


def test_a_record_saved_without_a_clock_time_is_sent_with_a_null_receipt_time(
    collector: Ingestor, store: Store, clock: FakeClock
):
    clock.set_synced(False)
    collector.handle_line(boot_line())
    collector.handle_line(sample_line(0))
    clock.set_synced(True)
    freeze_due(store, clock, 500)

    records = [r for row in rows(store, "SELECT body FROM uplink_batches") for r in json.loads(row["body"])["records"]]
    sample = next(r for r in records if r["kind"] == "sample")
    assert sample["edge_received_at"] is None
    assert {r["time_quality"] for r in records if r["kind"] == "event"} >= {"unsynced"}


# -- delivery ------------------------------------------------------------------------------------


def test_an_accepted_batch_clears_its_queue_rows_but_not_the_history(
    collector: Ingestor, store: Store, bound: Settings, clock: FakeClock
):
    collector.handle_line(boot_line())
    feed(collector, clock, 0, 3)
    samples = rows(store, "SELECT COUNT(*) AS n FROM samples")[0]["n"]
    cloud = Cloud()

    uplink(store, replace(bound, batch_max_records=3), clock, cloud).run_once()  # 4 samples + 3 events

    assert len(cloud.bodies) == 3
    assert outbox_count(store) == 0
    assert rows(store, "SELECT COUNT(*) AS n FROM samples")[0]["n"] == samples == 4
    accepted = rows(store, "SELECT state, body, receipt FROM uplink_batches")
    assert {r["state"] for r in accepted} == {"accepted"} and {r["body"] for r in accepted} == {None}
    assert json.loads(accepted[0]["receipt"])["status"] == "accepted"


def test_an_unavailable_cloud_gets_the_same_bytes_again_after_the_retry_after(
    collector: Ingestor, store: Store, bound: Settings, clock: FakeClock
):
    collector.handle_line(boot_line())
    feed(collector, clock, 0, 0)
    cloud = Cloud(Response(503, {"reason": "database_unavailable"}, retry_after=5.0))
    sender = uplink(store, bound, clock, cloud)

    sender.run_once()
    assert len(cloud.bodies) == 1 and outbox_count(store) == 4

    clock.advance(4)
    sender.run_once()
    assert len(cloud.bodies) == 1  # still inside Retry-After

    clock.advance(2)
    sender.run_once()
    assert len(cloud.bodies) == 2 and cloud.bodies[0] == cloud.bodies[1]
    assert outbox_count(store) == 0
    assert rows(store, "SELECT attempts FROM uplink_batches")[0]["attempts"] == 2


def test_a_lost_connection_or_cut_off_response_resends_identical_bytes(
    collector: Ingestor, store: Store, bound: Settings, clock: FakeClock
):
    collector.handle_line(boot_line())
    feed(collector, clock, 0, 0)
    cloud = Cloud(ConnectionError("response incomplete"))
    sender = uplink(store, bound, clock, cloud)

    sender.run_once()
    clock.advance(60)
    sender.run_once()

    assert len(cloud.bodies) == 2 and cloud.bodies[0] == cloud.bodies[1]
    assert outbox_count(store) == 0


def test_records_saved_during_an_outage_are_batched_without_waiting_for_the_cloud(
    collector: Ingestor, store: Store, bound: Settings, clock: FakeClock
):
    collector.handle_line(boot_line())
    feed(collector, clock, 0, 0)
    cloud = Cloud(*[Response(503, {"reason": "database_unavailable"}, retry_after=3600.0)])
    sender = uplink(store, bound, clock, cloud)
    sender.run_once()
    first = rows(store, "SELECT batch_id, body FROM uplink_batches ORDER BY batch_no")

    feed(collector, clock, 1, 1)
    sender.run_once()  # still backing off: freezes, does not send

    after = rows(store, "SELECT batch_id, body, state FROM uplink_batches ORDER BY batch_no")
    assert len(cloud.bodies) == 1
    assert len(after) == len(first) + 1 and {r["state"] for r in after} == {"pending"}
    assert [(r["batch_id"], r["body"]) for r in after[: len(first)]] == [(r["batch_id"], r["body"]) for r in first]


@pytest.mark.parametrize("status,reason", [(409, "digest_conflict"), (422, "schema_violation"), (403, "forbidden"), (413, "payload_too_large")])
def test_a_refused_batch_is_quarantined_and_never_sent_again(
    collector: Ingestor, store: Store, bound: Settings, clock: FakeClock, status: int, reason: str
):
    collector.handle_line(boot_line())
    feed(collector, clock, 0, 0)
    cloud = Cloud(Response(status, {"status": "rejected", "reason": reason}))
    sender = uplink(store, bound, clock, cloud)

    sender.run_once()
    clock.advance(3600)
    sender.run_once()

    assert len(cloud.bodies) == 1
    batch = rows(store, "SELECT state, quarantine_reason, last_status, body FROM uplink_batches")[0]
    assert (batch["state"], batch["quarantine_reason"], batch["last_status"]) == ("quarantined", reason, status)
    assert batch["body"] is not None
    assert outbox_count(store) == 4  # nothing is cleared


def test_a_quarantined_batch_does_not_stop_the_batches_after_it(
    collector: Ingestor, store: Store, bound: Settings, clock: FakeClock
):
    collector.handle_line(boot_line())
    feed(collector, clock, 0, 3)  # three batches of at most three records
    cloud = Cloud(Response(409, {"status": "conflict", "reason": "record_conflict"}))

    uplink(store, replace(bound, batch_max_records=3), clock, cloud).run_once()

    states = [r["state"] for r in rows(store, "SELECT state FROM uplink_batches ORDER BY batch_no")]
    assert states == ["quarantined", "accepted", "accepted"]


@pytest.mark.parametrize(
    "change",
    [
        {"batch_digest": "0" * 64},
        {"status": "pending"},
        {"batch_id": "other"},
        {"record_count": 1},
        {"accepted_at": None},
        {"accepted_at": ["2026-12-08"]},
    ],
)
def test_a_receipt_that_does_not_match_the_batch_clears_nothing(
    collector: Ingestor, store: Store, bound: Settings, clock: FakeClock, change: dict[str, object]
):
    collector.handle_line(boot_line())
    feed(collector, clock, 0, 0)

    def post(_url: str, body: bytes) -> Response:
        return Response(200, receipt(body, **change))

    Uplink(store, bound, clock, post=post).run_once()

    batch = rows(store, "SELECT state, quarantine_reason FROM uplink_batches")[0]
    assert (batch["state"], batch["quarantine_reason"]) == ("quarantined", "receipt_mismatch")
    assert outbox_count(store) == 4


def test_a_batch_unaccepted_for_seven_days_is_quarantined_without_a_new_id(
    collector: Ingestor, store: Store, bound: Settings, clock: FakeClock
):
    collector.handle_line(boot_line())
    feed(collector, clock, 0, 0)
    cloud = Cloud(ConnectionError("down"))
    sender = uplink(store, bound, clock, cloud)
    sender.run_once()
    clock.advance(7 * 86400 + 60)

    sender.run_once()

    assert len(cloud.bodies) == 1
    batch = rows(store, "SELECT state, quarantine_reason FROM uplink_batches")
    assert [(b["state"], b["quarantine_reason"]) for b in batch] == [("quarantined", "retry_window_expired")]


def test_a_freeze_that_fails_does_not_hold_back_batches_already_frozen(
    collector: Ingestor, store: Store, bound: Settings, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
):
    collector.handle_line(boot_line())
    feed(collector, clock, 0, 0)
    freeze_due(store, clock, 500)

    def full(*_args: object) -> int:
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr("telehealth_edge.uplink.outbox.freeze_due", full)
    cloud = Cloud()
    uplink(store, bound, clock, cloud).run_once()

    assert len(cloud.bodies) == 1 and outbox_count(store) == 0


def test_a_stop_request_ends_delivery_before_the_next_post(
    collector: Ingestor, store: Store, bound: Settings, clock: FakeClock
):
    collector.handle_line(boot_line())
    feed(collector, clock, 0, 3)  # 7 records, 3 per batch: 3 batches
    stop = threading.Event()

    def post(_url: str, body: bytes) -> Response:
        stop.set()
        return Response(200, receipt(body))

    Uplink(store, replace(bound, batch_max_records=3), clock, post=post).run_once(stop)

    states = [r["state"] for r in rows(store, "SELECT state FROM uplink_batches ORDER BY batch_no")]
    assert states == ["accepted", "pending", "pending"]


def test_more_than_a_thousand_failures_in_a_row_keep_the_same_bytes_coming(
    collector: Ingestor, store: Store, bound: Settings, clock: FakeClock
):
    collector.handle_line(boot_line())
    feed(collector, clock, 0, 0)
    cloud = Cloud(*[ConnectionError("down")] * 1100)
    sender = uplink(store, bound, clock, cloud)

    for _ in range(1100):
        sender.run_once()
        clock.advance(400)  # past the 300 s backoff cap, inside the 7-day window
    sender.run_once()

    assert len(cloud.bodies) == 1101 and len(set(cloud.bodies)) == 1
    assert outbox_count(store) == 0


# -- the real HTTP path ----------------------------------------------------------------------------


class _Handler(BaseHTTPRequestHandler):
    def _answer(self) -> None:
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.server.requests.append(self.command)  # type: ignore[attr-defined]
        status, headers, body = self.server.script if self.command == "POST" else (405, {}, b"{}")  # type: ignore[attr-defined]
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_POST = do_GET = _answer

    def log_message(self, *_args: object) -> None:
        pass


@pytest.fixture
def ingest() -> Iterator[ThreadingHTTPServer]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.script = (200, {}, b"{}")  # type: ignore[attr-defined]
    server.requests = []  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()
    thread.join()


def url_of(server: ThreadingHTTPServer) -> str:
    return f"http://127.0.0.1:{server.server_port}"


def test_a_redirect_is_not_followed_and_leaves_the_batch_pending(
    collector: Ingestor, store: Store, bound: Settings, clock: FakeClock, ingest: ThreadingHTTPServer
):
    collector.handle_line(boot_line())
    feed(collector, clock, 0, 0)
    ingest.script = (301, {"Location": url_of(ingest) + "/elsewhere"}, b"")  # type: ignore[attr-defined]

    Uplink(store, replace(bound, cloud_url=url_of(ingest)), clock).run_once()  # the real post_batch

    assert ingest.requests == ["POST"]  # type: ignore[attr-defined]  # following would add a body-less GET, answered 405
    assert [r["state"] for r in rows(store, "SELECT state FROM uplink_batches")] == ["pending"]
    assert outbox_count(store) == 4


@pytest.mark.parametrize("reply", [b"null", b"[1]", b'"accepted"'])
def test_a_200_whose_body_is_not_a_json_object_quarantines_the_batch(
    collector: Ingestor, store: Store, bound: Settings, clock: FakeClock, ingest: ThreadingHTTPServer, reply: bytes
):
    collector.handle_line(boot_line())
    feed(collector, clock, 0, 0)
    ingest.script = (200, {}, reply)  # type: ignore[attr-defined]

    Uplink(store, replace(bound, cloud_url=url_of(ingest)), clock).run_once()

    batch = rows(store, "SELECT state, quarantine_reason FROM uplink_batches")[0]
    assert (batch["state"], batch["quarantine_reason"]) == ("quarantined", "receipt_mismatch")


@pytest.mark.parametrize("header,expected", [("7", 7.0), ("inf", None), ("nan", None), ("-3", 0.0), ("Wed, 21 Oct 2026 07:28:00 GMT", None)])
def test_retry_after_is_taken_only_when_it_is_a_finite_number_of_seconds(
    ingest: ThreadingHTTPServer, header: str, expected: float | None
):
    ingest.script = (503, {"Retry-After": header}, b"{}")  # type: ignore[attr-defined]

    assert post_batch(url_of(ingest), b"{}").retry_after == expected


def test_the_uplink_needs_a_cloud_url(store: Store, settings: Settings, clock: FakeClock):
    with pytest.raises(ValueError, match="cloud URL"):
        Uplink(store, settings, clock)


# -- database versions ---------------------------------------------------------------------------


def _legacy_database(path: Path, version: int) -> sqlite3.Connection:
    conn = sqlite3.connect(path, isolation_level=None)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.executescript(store_module._SCHEMA)
    if version >= 2:
        conn.executescript(store_module._UPLINK_SCHEMA)
    if version >= 3:
        for statement in store_module._HEARTBEAT_STEPS:
            conn.execute(statement)
    if version >= 4:
        for statement in store_module._DEPLOYMENT_STEPS:
            conn.execute(statement)
    if version >= 5:
        for statement in store_module._DUST_CO_STEPS:
            conn.execute(statement)
    conn.execute(f"PRAGMA user_version = {version}")
    conn.execute(
        "INSERT INTO raw_lines (device_id, raw, status, time_quality, boot_id, mono_ms)"
        " VALUES ('uno-old', x'7b7d', 'accepted', 'synced', 'b', 1)"
    )
    return conn


def test_a_version_1_database_gains_the_uplink_tables_and_keeps_its_rows(tmp_path: Path) -> None:
    path = tmp_path / "old.db"
    _legacy_database(path, 1).close()

    opened = Store.open(path)
    try:
        assert opened.conn.execute("PRAGMA user_version").fetchone()[0] == store_module.SCHEMA_VERSION
        assert opened.conn.execute("SELECT COUNT(*) FROM raw_lines").fetchone()[0] == 1
        assert opened.conn.execute("SELECT COUNT(*) FROM uplink_outbox").fetchone()[0] == 0
    finally:
        opened.close()


def _old_sample(conn: sqlite3.Connection, seq: int) -> int:
    return conn.execute(
        "INSERT INTO samples (device_id, stream_id, seq, uptime_ms, temp_quality, rh_quality, light_quality,"
        " time_quality, boot_id, mono_ms, raw_line_id)"
        " VALUES ('uno-old', 's1', ?, 0, 'valid', 'valid', 'valid', 'synced', 'b', 1, 1)",
        (seq,),
    ).lastrowid


def _queue_old_sample(conn: sqlite3.Connection, seq: int) -> None:
    conn.execute(
        "INSERT INTO uplink_outbox (device_id, deployment_id, sample_row) VALUES ('uno-old', 'install-042', ?)",
        (_old_sample(conn, seq),),
    )


def _queue_old_event(conn: sqlite3.Connection) -> None:
    event = conn.execute(
        "INSERT INTO events (device_id, event_type, stream_id, after_sample_id, time_quality, boot_id, mono_ms, detail)"
        " VALUES ('uno-old', 'device_boot', 's1', 0, 'synced', 'b', 1, '{}')"
    ).lastrowid
    conn.execute(
        "INSERT INTO uplink_outbox (device_id, deployment_id, event_row) VALUES ('uno-old', 'install-042', ?)",
        (event,),
    )

def test_a_version_2_database_keeps_its_rows_and_learns_the_deployment_of_what_is_still_queued(tmp_path: Path) -> None:
    path = tmp_path / "v2.db"
    with closing(_legacy_database(path, 2)) as legacy:
        _old_sample(legacy, 0)
        _queue_old_sample(legacy, 1)

    opened = Store.open(path)
    try:
        assert opened.conn.execute("PRAGMA user_version").fetchone()[0] == store_module.SCHEMA_VERSION
        # Delivered before this version: the deployment is not known, so it is never resent. Still queued: known.
        assert [tuple(r) for r in opened.conn.execute("SELECT seq, deployment_id FROM samples ORDER BY seq")] == [(0, None), (1, "install-042")]
        assert opened.conn.execute("SELECT config_version FROM edge_config").fetchone()[0] is None
    finally:
        opened.close()


def test_a_version_4_database_gains_dust_and_co_and_keeps_its_old_samples_as_not_reported(tmp_path: Path) -> None:
    path = tmp_path / "v4.db"
    with closing(_legacy_database(path, 4)) as legacy:
        assert "dust_raw" not in [r[1] for r in legacy.execute("PRAGMA table_info(samples)")]
        _queue_old_sample(legacy, 0)

    opened = Store.open(path)
    try:
        assert opened.conn.execute("PRAGMA user_version").fetchone()[0] == store_module.SCHEMA_VERSION == 6
        old = opened.conn.execute("SELECT * FROM samples").fetchone()
        assert (old["seq"], old["temp_quality"]) == (0, "valid")
        assert (old["dust_raw"], old["dust_quality"], old["co_raw"], old["co_quality"]) == (None,) * 4
        assert (old["sound_raw"], old["sound_quality"]) == (None, None)
        # The pre-upgrade row is still queued and still builds a cloud record, without the new metrics.
        record = outbox.sample_record(opened, old["id"])
        assert sorted(record["metrics"]) == ["light_raw", "rh_pct", "temp_c"]
    finally:
        opened.close()


def test_a_version_5_database_gains_sound_and_keeps_its_old_samples_as_not_reported(tmp_path: Path) -> None:
    path = tmp_path / "v5.db"
    with closing(_legacy_database(path, 5)) as legacy:
        assert "sound_raw" not in [r[1] for r in legacy.execute("PRAGMA table_info(samples)")]
        _queue_old_sample(legacy, 0)
        legacy.execute("UPDATE samples SET dust_raw = 312, dust_quality = 'valid', co_raw = 300, co_quality = 'valid'")

    opened = Store.open(path)
    try:
        assert opened.conn.execute("PRAGMA user_version").fetchone()[0] == store_module.SCHEMA_VERSION == 6
        old = opened.conn.execute("SELECT * FROM samples").fetchone()
        assert (old["co_raw"], old["co_quality"]) == (300, "valid")
        assert (old["sound_raw"], old["sound_quality"]) == (None, None)
        record = outbox.sample_record(opened, old["id"])
        assert sorted(record["metrics"]) == ["co_raw", "dust_raw", "light_raw", "rh_pct", "temp_c"]
    finally:
        opened.close()


def test_a_version_1_database_upgrades_through_to_dust_co_and_sound_columns(tmp_path: Path) -> None:
    path = tmp_path / "v1-to-6.db"
    _legacy_database(path, 1).close()

    with closing(Store.open(path)) as opened:
        columns = {r[1] for r in opened.conn.execute("PRAGMA table_info(samples)")}
        assert {"dust_raw", "dust_quality", "co_raw", "co_quality", "sound_raw", "sound_quality"} <= columns


def test_opening_during_a_version_1_upgrade_does_not_repeat_its_steps(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "v1.db"
    _legacy_database(path, 1).close()
    connect = sqlite3.connect
    versions = []

    class InterleavedConnection(sqlite3.Connection):
        def execute(self, sql: str, parameters: tuple = ()) -> sqlite3.Cursor:
            cursor = super().execute(sql, parameters)
            if sql == "PRAGMA user_version" and not self.in_transaction and not versions:
                previous = cursor.fetchone()[0]
                with closing(Store.open(path)) as nested:
                    versions.append(nested.conn.execute("PRAGMA user_version").fetchone()[0])
                return super().execute("SELECT ?", (previous,))
            return cursor

    # The nested open must use an independent, uninstrumented connection.
    def first_connect(database: Path, **kwargs: object) -> sqlite3.Connection:
        monkeypatch.setattr(sqlite3, "connect", connect)
        return connect(database, factory=InterleavedConnection, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", first_connect)
    with closing(Store.open(path)) as opened:
        versions.append(opened.conn.execute("PRAGMA user_version").fetchone()[0])
    assert versions == [store_module.SCHEMA_VERSION] * 2


def test_wal_setup_retries_a_busy_initial_switch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "pre-wal.db"
    connect = sqlite3.connect
    with closing(_legacy_database(path, 1)) as reader:
        assert reader.execute("PRAGMA journal_mode = DELETE").fetchone()[0] == "delete"
        reader.execute("BEGIN")
        reader.execute("SELECT * FROM raw_lines").fetchall()

        class ReleasingConnection(sqlite3.Connection):
            def execute(self, sql: str, parameters: tuple = ()) -> sqlite3.Cursor:
                try:
                    return super().execute(sql, parameters)
                except sqlite3.OperationalError as error:
                    if sql == "PRAGMA journal_mode = WAL" and error.sqlite_errorcode == sqlite3.SQLITE_BUSY:
                        reader.execute("ROLLBACK")
                    raise

        def connect_without_wait(database: Path, *, isolation_level: str | None, timeout: float) -> sqlite3.Connection:
            return connect(database, isolation_level=isolation_level, timeout=0, factory=ReleasingConnection)

        monkeypatch.setattr(sqlite3, "connect", connect_without_wait)
        monkeypatch.setattr(store_module.time, "sleep", lambda _seconds: None)
        with closing(Store.open(path)) as opened:
            assert opened.conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


def test_opening_the_current_schema_does_not_need_the_write_lock(store: Store, settings: Settings) -> None:
    before = store.conn.execute("PRAGMA data_version").fetchone()[0]
    with store.transaction(), closing(Store.open(settings.db_path)) as reopened:
        assert reopened.conn.execute("PRAGMA user_version").fetchone()[0] == store_module.SCHEMA_VERSION
    assert store.conn.execute("PRAGMA data_version").fetchone()[0] == before


def test_a_failed_migration_rolls_back_earlier_steps(tmp_path: Path) -> None:
    path = tmp_path / "broken-v1.db"
    with closing(_legacy_database(path, 1)) as legacy:
        legacy.execute("CREATE TABLE edge_config (id INTEGER PRIMARY KEY)")
        with pytest.raises(sqlite3.OperationalError, match="edge_config already exists"):
            Store.open(path)
        assert legacy.execute("PRAGMA user_version").fetchone()[0] == 1
        assert legacy.execute("SELECT name FROM sqlite_master WHERE name = 'uplink_outbox'").fetchone() is None
        assert legacy.execute("SELECT COUNT(*) FROM raw_lines").fetchone()[0] == 1


def test_legacy_collector_preserves_bindings_written_before_and_after_v4(tmp_path: Path) -> None:
    path = tmp_path / "v3.db"
    with closing(_legacy_database(path, 3)) as legacy:
        legacy.execute("BEGIN")
        _queue_old_sample(legacy, 0)
        _queue_old_event(legacy)
        legacy.execute("COMMIT")
        with closing(Store.open(path)) as opened:
            legacy.execute("BEGIN")
            _queue_old_sample(legacy, 1)
            _queue_old_event(legacy)
            legacy.execute("COMMIT")
            legacy.execute("DELETE FROM uplink_outbox")
            for table in ("samples", "events"):
                assert [row[0] for row in opened.conn.execute(f"SELECT deployment_id FROM {table}")] == ["install-042"] * 2


def test_v4_retakes_jobs_without_sending_or_settling_from_legacy_batches(tmp_path: Path, clock: FakeClock) -> None:
    path = tmp_path / "v3.db"
    with closing(Store(_legacy_database(path, 3))) as legacy:
        with legacy.transaction():
            legacy.conn.execute(
                "INSERT INTO backfill_jobs (request_id, device_id, stream_id, from_seq, to_seq, sample_cursor, state)"
                " VALUES (1, 'uno-old', 's1', 0, 1, -1, 'queued')"
            )
            accepted, refused, pending = [
                outbox.insert_batch(legacy, clock, "uno-old", "old-install", [{"seq": seq}], 1) for seq in range(3)
            ]
        outbox.mark_accepted(legacy, accepted, {"accepted_at": "2026-12-08T12:00:01Z"})
        outbox.quarantine(legacy, refused, "outside_assignment", 403, "old deployment")

    with closing(Store.open(path)) as opened:
        assert backfill.progress(opened) == []
        assert opened.conn.execute("SELECT 1 FROM uplink_batches WHERE batch_id = ?", (pending,)).fetchone() is None
        assert [
            tuple(row)
            for row in opened.conn.execute("SELECT batch_id, receipt IS NOT NULL, body IS NOT NULL FROM uplink_batches ORDER BY batch_no")
        ] == [(accepted, 1, 0), (refused, 0, 1)]
        backfill.register(opened, [backfill.Request(1, "uno-old", "new-install", "s1", 0, 1)])
        backfill.freeze_due(opened, clock, 5, 5)
        backfill.settle(opened)
        assert backfill.progress(opened) == [{"request_id": 1, "state": "done", "resent": 0}]
        with opened.transaction():
            replacement = outbox.insert_batch(opened, clock, "uno-old", "new-install", [{"seq": 0}])
        assert replacement != pending
