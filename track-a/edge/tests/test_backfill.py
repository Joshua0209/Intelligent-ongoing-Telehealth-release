"""Resending history at the cloud's request (telehealth_edge/backfill.py)."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import timedelta

import pytest

from telehealth_edge import backfill, edgeconfig, outbox
from telehealth_edge.backfill import Request
from telehealth_edge.clock import format_utc
from telehealth_edge.config import Settings
from telehealth_edge.ingest import Ingestor
from telehealth_edge.store import Store
from telehealth_edge.uplink import Response, Uplink

from .conftest import FakeClock, boot_line, rows
from .test_uplink import Cloud, feed, receipt

STREAM = "serial-001"


@pytest.fixture
def bound(settings: Settings) -> Settings:
    return replace(settings, deployment_id="install-042", cloud_url="http://cloud.test")


@pytest.fixture
def collector(store: Store, bound: Settings, clock: FakeClock) -> Ingestor:
    ing = Ingestor(store, bound, clock, port="/dev/test-port")
    ing.start()
    ing.usb_attached()
    return ing


def delivered(collector: Ingestor, store: Store, bound: Settings, clock: FakeClock, last_seq: int) -> Cloud:
    """Samples 0..last_seq saved and accepted by a cloud that answers every batch properly."""
    collector.handle_line(boot_line())
    feed(collector, clock, 0, last_seq)
    cloud = Cloud()
    Uplink(store, bound, clock, post=cloud, jitter=lambda: 0.0).run_once()
    assert rows(store, "SELECT COUNT(*) AS n FROM uplink_outbox")[0]["n"] == 0
    return cloud


def request(first: int, last: int, request_id: int = 1) -> Request:
    return Request(request_id, "uno-test", "install-042", STREAM, first, last)


def cycle(store: Store, bound: Settings, clock: FakeClock, cloud: Cloud) -> None:
    Uplink(store, bound, clock, post=cloud, jitter=lambda: 0.0).run_once()


def records_of(bodies: list[bytes]) -> list[dict]:
    return [record for body in bodies for record in json.loads(body)["records"]]


def sample_keys(records: list[dict]) -> list[tuple[str, int]]:
    return sorted((r["stream_id"], r["seq"]) for r in records if r["kind"] == "sample")


def job(store: Store) -> dict:
    return rows(store, "SELECT state, resent, frozen_all FROM backfill_jobs")[0]


# -- what is resent ------------------------------------------------------------------------------


def test_a_request_resends_the_delivered_records_under_their_original_keys_in_new_batches(collector, store, bound, clock):
    first = delivered(collector, store, bound, clock, 9)
    backfill.register(store, [request(0, 9)])

    again = Cloud()
    cycle(store, bound, clock, again)

    originals, resent = records_of(first.bodies), records_of(again.bodies)
    assert sample_keys(resent) == [(STREAM, seq) for seq in range(10)]
    assert {r["event_id"] for r in resent if r["kind"] == "event"} <= {r["event_id"] for r in originals if r["kind"] == "event"}
    by_key = {(r["stream_id"], r["seq"]): r for r in originals if r["kind"] == "sample"}
    assert all(by_key[(r["stream_id"], r["seq"])] == r for r in resent if r["kind"] == "sample")  # same record, same bytes
    assert {json.loads(b)["batch_id"] for b in again.bodies}.isdisjoint({json.loads(b)["batch_id"] for b in first.bodies})
    assert {json.loads(b)["deployment_id"] for b in again.bodies} == {"install-042"}
    assert job(store) == {"state": "done", "resent": len(resent), "frozen_all": 1}
    assert backfill.progress(store) == [{"request_id": 1, "state": "done", "resent": len(resent)}]
    assert rows(store, "SELECT COUNT(*) AS n FROM uplink_outbox")[0]["n"] == 0  # a resend queues nothing


def test_only_the_requested_range_is_resent(collector, store, bound, clock):
    delivered(collector, store, bound, clock, 9)
    backfill.register(store, [request(3, 5)])
    again = Cloud()
    cycle(store, bound, clock, again)
    assert sample_keys(records_of(again.bodies)) == [(STREAM, 3), (STREAM, 4), (STREAM, 5)]


def test_events_of_the_stream_follow_its_samples_and_the_streamless_ones_stay_home(collector, store, bound, clock):
    delivered(collector, store, bound, clock, 2)
    stream_events = {r["id"] for r in rows(store, "SELECT id FROM events WHERE stream_id = ?", STREAM)}
    assert stream_events and rows(store, "SELECT 1 FROM events WHERE stream_id IS NULL")
    backfill.register(store, [request(0, 2)])
    again = Cloud()
    cycle(store, bound, clock, again)
    assert {r["event_id"] for r in records_of(again.bodies) if r["kind"] == "event"} == {f"event-{i}" for i in stream_events}


def test_records_still_waiting_for_the_cloud_are_not_resent(collector, store, bound, clock):
    collector.handle_line(boot_line())
    feed(collector, clock, 0, 4)
    cycle(store, bound, clock, Cloud(ConnectionError("down")))  # saved and queued, never accepted
    backfill.register(store, [request(0, 4)])
    cycle(store, bound, clock, Cloud(ConnectionError("still down")))
    assert rows(store, "SELECT COUNT(*) AS n FROM uplink_batches WHERE backfill_request_id = 1")[0]["n"] == 0
    assert job(store) == {"state": "done", "resent": 0, "frozen_all": 1}


def test_samples_saved_without_a_trusted_clock_are_not_resent(collector, store, bound, clock):
    collector.handle_line(boot_line())
    clock.set_synced(False)
    feed(collector, clock, 0, 2)  # saved with no edge_received_at
    clock.set_synced(True)
    feed(collector, clock, 3, 5)
    Uplink(store, bound, clock, post=Cloud(), jitter=lambda: 0.0).run_once()
    backfill.register(store, [request(0, 5)])
    again = Cloud()
    cycle(store, bound, clock, again)
    assert sample_keys(records_of(again.bodies)) == [(STREAM, 3), (STREAM, 4), (STREAM, 5)]


def test_records_without_a_deployment_are_not_resent(collector, store, bound, clock):
    delivered(collector, store, bound, clock, 4)
    store.conn.execute("UPDATE samples SET deployment_id = NULL WHERE seq < 3")  # as saved before a deployment was set
    backfill.register(store, [request(0, 4)])
    again = Cloud()
    cycle(store, bound, clock, again)
    assert sample_keys(records_of(again.bodies)) == [(STREAM, 3), (STREAM, 4)]


def test_only_the_requested_deployment_is_resent(
    collector: Ingestor, store: Store, bound: Settings, clock: FakeClock
) -> None:
    delivered(collector, store, bound, clock, 5)
    store.conn.execute("UPDATE samples SET deployment_id = 'install-043' WHERE seq >= 3")
    store.conn.execute("UPDATE events SET deployment_id = 'install-043' WHERE stream_id = ?", (STREAM,))
    backfill.register(store, [request(0, 5)])
    again = Cloud()
    cycle(store, bound, clock, again)
    batches = [json.loads(body) for body in again.bodies]
    assert {batch["deployment_id"] for batch in batches} == {"install-042"}
    resent = records_of(again.bodies)
    assert sample_keys(resent) == [(STREAM, seq) for seq in (0, 1, 2)]
    assert all(record["kind"] == "sample" for record in resent)
    assert job(store)["state"] == "done"


def test_records_older_than_the_cloud_grace_do_not_sink_the_resend(
    collector: Ingestor, store: Store, bound: Settings, clock: FakeClock
) -> None:
    delivered(collector, store, bound, clock, 5)
    boundary = clock.now() - timedelta(days=8)
    stale = format_utc(boundary - timedelta(milliseconds=1))
    store.conn.execute("UPDATE samples SET edge_received_at = ? WHERE seq < 3", (stale,))
    store.conn.execute("UPDATE samples SET edge_received_at = ? WHERE seq = 3", (format_utc(boundary),))
    store.conn.execute("UPDATE events SET observed_at = ? WHERE stream_id = ?", (stale, STREAM))
    backfill.register(store, [request(0, 5)])
    again = Cloud()
    cycle(store, bound, clock, again)
    resent = records_of(again.bodies)
    assert sample_keys(resent) == [(STREAM, seq) for seq in (3, 4, 5)]
    assert all(record["kind"] == "sample" for record in resent)
    assert job(store) == {"state": "done", "resent": 3, "frozen_all": 1}


# -- pace ----------------------------------------------------------------------------------------


def test_the_records_per_minute_budget_spreads_a_request_over_cycles(collector, store, bound, clock):
    delivered(collector, store, bound, clock, 9)
    # 60 records a minute, one cycle every 5 seconds: five records per cycle.
    edgeconfig.consider(store, "edge-slow", {"batch_period_s": 5, "heartbeat_period_s": 60, "backfill_records_per_min": 60}, None, clock.now())
    backfill.register(store, [request(0, 9)])

    sent: list[int] = []
    cloud = Cloud()
    for _ in range(6):
        before = len(cloud.bodies)
        cycle(store, bound, clock, cloud)
        sent.append(sum(len(json.loads(b)["records"]) for b in cloud.bodies[before:]))
        clock.advance(5)
        if job(store)["state"] == "done":
            break
    assert max(sent) == 5 and sent[0] == 5
    assert job(store)["state"] == "done" and sum(sent) == job(store)["resent"]


def test_pending_resends_consume_the_freezing_budget(
    collector: Ingestor, store: Store, bound: Settings, clock: FakeClock
) -> None:
    delivered(collector, store, bound, clock, 9)
    backfill.register(store, [request(0, 9)])
    assert backfill.freeze_due(store, clock, 3, 3) == 1
    assert backfill.freeze_due(store, clock, 5, 3) == 1
    assert backfill.freeze_due(store, clock, 5, 3) == 0
    assert [r["record_count"] for r in rows(
        store, "SELECT record_count FROM uplink_batches WHERE state = 'pending' ORDER BY batch_no"
    )] == [3, 2]


def test_recovery_paces_frozen_resends_but_sends_live_batches_and_quarantines_expired_ones(
    collector: Ingestor, store: Store, bound: Settings, clock: FakeClock
) -> None:
    delivered(collector, store, bound, clock, 9)
    backfill.register(store, [request(0, 9)])
    assert backfill.freeze_due(store, clock, 6, 3) == 2
    with store.transaction():
        expired = outbox.insert_batch(store, clock, "uno-test", "install-042", [{"seq": 6}], 2)
        store.conn.execute(
            "UPDATE uplink_batches SET batch_created_at = '2026-11-29T12:00:00Z' WHERE batch_id = ?", (expired,)
        )
    # One record per cycle, but even a pre-existing batch of three must not get stuck.
    edgeconfig.consider(
        store, "edge-slow", {"batch_period_s": 60, "heartbeat_period_s": 60, "backfill_records_per_min": 1},
        None, clock.now(),
    )
    feed(collector, clock, 10, 10)
    again = Cloud()
    cycle(store, bound, clock, again)
    assert sample_keys(records_of(again.bodies)) == [(STREAM, seq) for seq in (0, 1, 2, 10)]
    assert rows(
        store, "SELECT state, quarantine_reason FROM uplink_batches WHERE batch_id = ?", expired
    ) == [{"state": "quarantined", "quarantine_reason": "retry_window_expired"}]
    cycle(store, bound, clock, again)
    assert sample_keys(records_of(again.bodies[2:])) == [(STREAM, seq) for seq in (3, 4, 5)]


def test_a_job_stays_queued_until_everything_it_froze_was_accepted(collector, store, bound, clock):
    delivered(collector, store, bound, clock, 4)
    backfill.register(store, [request(0, 4)])
    down = Cloud(*[ConnectionError("down")] * 5)
    cycle(store, bound, clock, down)
    assert job(store)["state"] == "queued" and job(store)["frozen_all"] == 1
    clock.advance(400)
    cycle(store, bound, clock, Cloud())
    assert job(store)["state"] == "done"


def test_nothing_is_frozen_while_the_clock_is_untrusted(collector, store, bound, clock):
    delivered(collector, store, bound, clock, 4)
    backfill.register(store, [request(0, 4)])
    clock.set_synced(False)
    assert backfill.freeze_due(store, clock, 100, 100) == 0
    assert job(store)["state"] == "queued" and job(store)["resent"] == 0
    clock.set_synced(True)
    assert backfill.freeze_due(store, clock, 100, 100) > 0


# -- how a job ends ------------------------------------------------------------------------------


def test_a_resend_the_cloud_refuses_fails_the_job(collector, store, bound, clock):
    delivered(collector, store, bound, clock, 4)
    backfill.register(store, [request(0, 4)])
    cycle(store, bound, clock, Cloud(Response(409, {"status": "conflict", "reason": "record_conflict"})))
    assert job(store)["state"] == "failed"
    assert backfill.progress(store) == [{"request_id": 1, "state": "failed", "resent": job(store)["resent"]}]
    # the samples' batch was refused and stays for inspection; the events' batch was not part of the conflict
    assert [r["state"] for r in rows(store, "SELECT state FROM uplink_batches WHERE backfill_request_id = 1 ORDER BY batch_no")] == ["quarantined", "accepted"]


def test_a_request_is_taken_once_and_keeps_its_place(collector, store, bound, clock):
    delivered(collector, store, bound, clock, 9)
    edgeconfig.consider(store, "edge-slow", {"batch_period_s": 5, "heartbeat_period_s": 60, "backfill_records_per_min": 60}, None, clock.now())
    backfill.register(store, [request(0, 9)])
    cycle(store, bound, clock, Cloud())
    midway = job(store)
    assert midway["state"] == "queued" and midway["resent"] == 5
    backfill.register(store, [request(0, 9)])  # the next heartbeat lists it again
    assert job(store) == midway
    assert len(rows(store, "SELECT request_id FROM backfill_jobs")) == 1


def test_a_request_the_cloud_stops_listing_is_cancelled_and_then_forgotten(collector, store, bound, clock):
    delivered(collector, store, bound, clock, 9)
    backfill.register(store, [request(0, 9, 1), request(0, 9, 2)])
    backfill.register(store, [request(0, 9, 2)])  # 1 was closed by the cloud before the Pi started on it
    assert [(r["request_id"], r["state"]) for r in rows(store, "SELECT request_id, state FROM backfill_jobs ORDER BY 1")] == [(1, "cancelled"), (2, "queued")]
    assert [p["request_id"] for p in backfill.progress(store)] == [2]  # a cancelled job is not reported
    cycle(store, bound, clock, Cloud())
    assert rows(store, "SELECT COUNT(*) AS n FROM uplink_batches WHERE backfill_request_id = 1")[0]["n"] == 0
    backfill.register(store, [])
    assert [r["request_id"] for r in rows(store, "SELECT request_id FROM backfill_jobs")] == []


def test_a_finished_job_is_reported_until_the_cloud_stops_listing_it(collector, store, bound, clock):
    delivered(collector, store, bound, clock, 4)
    backfill.register(store, [request(0, 4)])
    cycle(store, bound, clock, Cloud())
    assert [p["state"] for p in backfill.progress(store)] == ["done"]
    backfill.register(store, [request(0, 4)])  # not closed yet: still listed, still reported
    assert [p["state"] for p in backfill.progress(store)] == ["done"]
    backfill.register(store, [])
    assert backfill.progress(store) == []


def test_the_resent_bodies_are_frozen_like_any_batch_and_resent_byte_for_byte(collector, store, bound, clock):
    delivered(collector, store, bound, clock, 4)
    backfill.register(store, [request(0, 4)])
    cloud = Cloud(ConnectionError("cut off"))
    cycle(store, bound, clock, cloud)
    clock.advance(400)
    cycle(store, bound, clock, cloud)
    assert len(cloud.bodies) == 3 and cloud.bodies[0] == cloud.bodies[1]  # the second batch follows in the second cycle
    assert json.loads(cloud.bodies[0])["batch_id"] == receipt(cloud.bodies[1])["batch_id"]
