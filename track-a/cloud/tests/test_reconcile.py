"""Backfill comparison (cloud-design.md section 8, section 12 "遙測庫還原到較早時點").

The Pi says how many samples it has had accepted; the telemetry store says how many it holds. A gap that lasts
two heartbeat periods becomes a request, the next heartbeat answer hands it over, and the request closes when the
counts agree.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import timedelta

import psycopg
import pytest
from fastapi.testclient import TestClient

from telehealth_cloud.app import create_app
from telehealth_cloud.config import Settings
from telehealth_cloud.device_app import create_device_app
from telehealth_cloud.fake_pi import (
    HEARTBEAT_PATH,
    make_batch,
    make_device_report,
    make_heartbeat,
    make_sample,
    make_stream_report,
)
from telehealth_cloud.reconcile import Outcome, reconcile_once

from .conftest import identity_headers
from .test_device import NOW, Clock

PERIOD = 60
STREAM = "s1"


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def device(control_database_url, database_url, control, db, clock) -> Iterator[TestClient]:
    settings = Settings(database_url=database_url, control_database_url=control_database_url)
    with TestClient(create_device_app(settings, clock=clock), headers=identity_headers()) as client:
        yield client


@pytest.fixture
def ingest(control_database_url, database_url, control, db, clock) -> Iterator[TestClient]:
    settings = Settings(database_url=database_url, control_database_url=control_database_url)
    with TestClient(create_app(settings, clock=clock), headers=identity_headers()) as client:
        yield client


def beat(device: TestClient, clock: Clock, delivered: int, *, untimed: int = 0, backfill=None, first_seq: int = 0) -> dict:
    """A heartbeat of the Pi that has had `delivered` samples of stream s1 accepted (seq first_seq..)."""
    streams = [make_stream_report(STREAM, first_seq, first_seq + delivered - 1, delivered, untimed)] if delivered else []
    body = make_heartbeat(clock.now, [make_device_report("uno-1", "dep-1", streams)], backfill=backfill)
    reply = device.post(HEARTBEAT_PATH, content=body)
    assert reply.status_code == 200, reply.text
    return reply.json()


def hold(db: psycopg.Connection, count: int, *, deployment: str = "dep-1") -> None:
    """The telemetry store's watermark for stream s1 in a deployment."""
    db.execute(
        "INSERT INTO stream_watermark (device_id, deployment_id, stream_id, sample_count, min_seq, max_seq)"
        " VALUES ('uno-1', %s, %s, %s, 0, 9)"
        " ON CONFLICT (device_id, deployment_id, stream_id) DO UPDATE SET sample_count = EXCLUDED.sample_count",
        (deployment, STREAM, count),
    )


@dataclass(frozen=True)
class Answered:
    rows: list[tuple]

    def fetchall(self) -> list[tuple]:
        return self.rows


class AfterTheRead:
    """The telemetry connection of a comparison, with something that happens right after each query was answered."""

    def __init__(self, db: psycopg.Connection, then: Callable[[], None]) -> None:
        self._db = db
        self._then = then

    def execute(self, *args, **kwargs) -> Answered:
        rows = self._db.execute(*args, **kwargs).fetchall()
        self._then()
        return Answered(rows)


def reconcile(control: psycopg.Connection, db: psycopg.Connection, clock: Clock) -> Outcome:
    return reconcile_once(control, db, clock.now)


def requests(control: psycopg.Connection) -> list[tuple]:
    return control.execute(
        "SELECT request_id, stream_id, from_seq, to_seq, edge_count, cloud_count, state, outcome FROM backfill_request ORDER BY request_id"
    ).fetchall()


def run_periods(device, control, db, clock, delivered: int, periods: int) -> list[Outcome]:
    """One heartbeat and one comparison per period, starting now."""
    outcomes = []
    for _ in range(periods):
        beat(device, clock, delivered)
        outcomes.append(reconcile(control, db, clock))
        clock.advance(PERIOD)
    return outcomes


# -- when a request is made ----------------------------------------------------------------------


def test_a_cloud_that_holds_what_the_pi_delivered_asks_for_nothing(device, control, db, clock):
    hold(db, 10)
    assert run_periods(device, control, db, clock, 10, 4) == [Outcome()] * 4
    assert requests(control) == []


def test_a_gap_that_lasts_two_heartbeat_periods_becomes_one_request_for_the_streams_range(device, control, db, clock):
    hold(db, 4)
    outcomes = run_periods(device, control, db, clock, 10, 5)
    assert [o.opened for o in outcomes] == [0, 0, 1, 0, 0]  # the third heartbeat: two full periods after the first
    assert requests(control) == [(1, STREAM, 0, 9, 10, 4, "open", None)]


def test_a_gap_that_closes_by_itself_is_not_requested_and_the_clock_starts_again_for_the_next(device, control, db, clock):
    hold(db, 4)
    run_periods(device, control, db, clock, 10, 2)
    hold(db, 10)  # the batches in flight arrived
    run_periods(device, control, db, clock, 10, 1)
    assert control.execute("SELECT mismatch_since FROM presence_stream").fetchone() == (None,)
    hold(db, 3)
    outcomes = run_periods(device, control, db, clock, 10, 2)
    assert [o.opened for o in outcomes] == [0, 0] and requests(control) == []  # the new gap has lasted one period only


def test_a_stream_the_cloud_has_never_seen_counts_as_empty(device, control, db, clock):
    outcomes = run_periods(device, control, db, clock, 10, 3)
    assert [o.opened for o in outcomes] == [0, 0, 1]
    assert requests(control)[0][5] == 0


def test_a_cloud_that_holds_more_than_the_pi_is_not_a_gap(device, control, db, clock):
    hold(db, 12)
    run_periods(device, control, db, clock, 10, 4)
    assert requests(control) == []


def test_a_pi_that_stopped_reporting_is_not_asked_anything(device, control, db, clock):
    hold(db, 4)
    run_periods(device, control, db, clock, 10, 2)
    beat(device, clock, 10)  # the third heartbeat: the request would be due now
    clock.advance(10 * PERIOD)  # and then silence
    assert reconcile(control, db, clock) == Outcome()
    assert requests(control) == []


def test_a_device_whose_assignment_ended_is_not_asked(device, control, db, clock):
    hold(db, 4)
    run_periods(device, control, db, clock, 10, 2)
    beat(device, clock, 10)  # the third heartbeat: the request would be due now
    control.execute("UPDATE assignment SET valid_to = %s WHERE device_id = 'uno-1'", (clock.now - timedelta(seconds=1),))
    assert reconcile(control, db, clock) == Outcome()
    assert requests(control) == []


def test_a_gap_is_found_when_an_earlier_deployment_of_the_stream_holds_the_samples_the_current_one_lacks(
    device, control, db, clock
):
    hold(db, 4)
    hold(db, 20, deployment="dep-0")  # added to dep-1's, it would be more than the Pi delivered and hide the gap
    outcomes = run_periods(device, control, db, clock, 10, 3)
    assert [o.opened for o in outcomes] == [0, 0, 1]
    assert requests(control)[0][4:6] == (10, 4)


def test_a_device_whose_assignment_has_a_scheduled_end_is_asked_until_it_comes(device, control, db, clock):
    hold(db, 4)
    control.execute("UPDATE assignment SET valid_to = %s WHERE device_id = 'uno-1'", (clock.now + timedelta(days=1),))
    outcomes = run_periods(device, control, db, clock, 10, 3)
    assert [o.opened for o in outcomes] == [0, 0, 1]


def test_only_one_comparison_runs_at_a_time(control_database_url, control, db, clock):
    with psycopg.connect(control_database_url, autocommit=True) as other, other.transaction():
        other.execute("SELECT 1 FROM coordination_lock WHERE name = 'reconcile' FOR NO KEY UPDATE")
        assert reconcile(control, db, clock) == Outcome(skipped=True)
    assert reconcile(control, db, clock) == Outcome()


# -- the request and its end ---------------------------------------------------------------------


def open_one(device, control, db, clock, delivered: int = 10, held: int = 4) -> dict:
    hold(db, held)
    run_periods(device, control, db, clock, delivered, 3)
    assert len(requests(control)) == 1
    return beat(device, clock, delivered)  # the answer that carries it


def test_the_next_heartbeat_answer_carries_the_request(device, control, db, clock):
    answer = open_one(device, control, db, clock)
    assert answer["backfill"] == [
        {"request_id": 1, "device_id": "uno-1", "deployment_id": "dep-1", "stream_id": STREAM, "from_seq": 0, "to_seq": 9}
    ]


def test_a_request_closes_matched_when_the_cloud_holds_what_the_pi_delivered(device, control, db, clock):
    open_one(device, control, db, clock)
    clock.advance(PERIOD)
    beat(device, clock, 10, backfill=[{"request_id": 1, "state": "queued", "resent": 5}])
    assert reconcile(control, db, clock) == Outcome()  # resending, the cloud has not caught up
    hold(db, 10)
    clock.advance(PERIOD)
    beat(device, clock, 10, backfill=[{"request_id": 1, "state": "done", "resent": 10}])
    assert reconcile(control, db, clock) == Outcome(matched=1)
    assert requests(control) == [(1, STREAM, 0, 9, 10, 4, "closed", "matched")]
    assert beat(device, clock, 10)["backfill"] == []


def test_a_request_the_pi_finished_without_closing_the_gap_ends_unmatched_and_is_not_repeated(device, control, db, clock):
    open_one(device, control, db, clock)
    hold(db, 8)  # the Pi resent all it has; two samples are not restorable
    clock.advance(PERIOD)
    beat(device, clock, 10, backfill=[{"request_id": 1, "state": "done", "resent": 8}])
    assert reconcile(control, db, clock) == Outcome(unmatched=1)
    assert control.execute("SELECT outcome, closed_edge_count, closed_cloud_count FROM backfill_request").fetchone() == ("unmatched", 10, 8)

    outcomes = run_periods(device, control, db, clock, 10, 5)  # the same gap stays: nothing new to ask
    assert sum(o.opened for o in outcomes) == 0 and len(requests(control)) == 1


def test_a_wider_gap_after_an_unmatched_one_is_asked_for_again(device, control, db, clock):
    open_one(device, control, db, clock)
    hold(db, 8)
    clock.advance(PERIOD)
    beat(device, clock, 10, backfill=[{"request_id": 1, "state": "done", "resent": 8}])
    reconcile(control, db, clock)
    hold(db, 5)  # the store was restored again
    outcomes = run_periods(device, control, db, clock, 10, 3)
    assert [o.opened for o in outcomes] == [0, 0, 1]
    assert [r[0] for r in requests(control)] == [1, 2]


def test_a_request_the_pi_failed_ends_unmatched(device, control, db, clock):
    open_one(device, control, db, clock)
    clock.advance(PERIOD)
    beat(device, clock, 10, backfill=[{"request_id": 1, "state": "failed", "resent": 3}])
    assert reconcile(control, db, clock) == Outcome(unmatched=1)


def test_a_request_stays_open_while_the_pi_is_still_working_on_it(device, control, db, clock):
    open_one(device, control, db, clock)
    for _ in range(5):
        clock.advance(PERIOD)
        beat(device, clock, 10, backfill=[{"request_id": 1, "state": "queued", "resent": 1}])
        assert reconcile(control, db, clock) == Outcome()
    assert requests(control)[0][6] == "open"


def test_a_request_for_a_stream_the_pi_no_longer_reports_is_withdrawn_and_stops_using_a_place_in_its_answer(
    device, control, db, clock
):
    open_one(device, control, db, clock)
    clock.advance(PERIOD)
    assert beat(device, clock, 0)["backfill"] != []  # the stream is gone from the report, the answer still lists the request
    assert reconcile(control, db, clock) == Outcome(withdrawn=1)
    assert requests(control)[0][6:] == ("closed", "withdrawn")
    clock.advance(PERIOD)
    assert beat(device, clock, 0)["backfill"] == []


def test_a_request_whose_device_is_no_longer_assigned_is_withdrawn(device, control, db, clock):
    open_one(device, control, db, clock)
    control.execute("UPDATE assignment SET valid_to = %s WHERE device_id = 'uno-1'", (clock.now - timedelta(seconds=1),))
    assert reconcile(control, db, clock) == Outcome(withdrawn=1)
    assert requests(control)[0][6:] == ("closed", "withdrawn")


def test_a_request_of_a_pi_that_is_not_heard_from_stays_open(device, control, db, clock):
    open_one(device, control, db, clock)
    clock.advance(10 * PERIOD)  # the Pi may be off: it cannot be asked, so nothing is concluded
    assert reconcile(control, db, clock) == Outcome()
    assert requests(control)[0][6] == "open"


def test_a_withdrawn_request_does_not_hide_an_earlier_gap_known_to_be_unrecoverable(device, control, db, clock):
    open_one(device, control, db, clock)
    hold(db, 8)
    clock.advance(PERIOD)
    beat(device, clock, 10, backfill=[{"request_id": 1, "state": "done", "resent": 8}])
    assert reconcile(control, db, clock) == Outcome(unmatched=1)  # two samples are not restorable
    control.execute(  # a later request of the same stream that was withdrawn
        "INSERT INTO backfill_request (reporter_id, device_id, deployment_id, stream_id, from_seq, to_seq, edge_count,"
        " cloud_count, created_at, state, outcome, closed_at)"
        " VALUES ('rp-1', 'uno-1', 'dep-1', 's1', 0, 9, 10, 5, %(at)s, 'closed', 'withdrawn', %(at)s)",
        {"at": clock.now},
    )
    outcomes = run_periods(device, control, db, clock, 10, 5)  # the same two-sample gap is still not news
    assert sum(o.opened for o in outcomes) == 0


def test_a_pi_that_finishes_after_the_count_was_read_is_not_judged_by_that_count(
    device, control_database_url, control, db, clock
):
    # The Pi's resend reaches the store and its `done` is committed right after the comparison read the store's count.
    # Reading the Pi's side after the store would pair that `done` with the older count and call the request
    # `unmatched`; reading it before sees the request still running.
    open_one(device, control, db, clock)
    with psycopg.connect(control_database_url, autocommit=True) as pi:

        def the_resend_arrives_and_the_pi_reports_done() -> None:
            hold(db, 10)
            pi.execute("UPDATE backfill_request SET edge_state = 'done', edge_resent = 6, edge_done_at = %s", (clock.now,))

        meanwhile = AfterTheRead(db, the_resend_arrives_and_the_pi_reports_done)
        assert reconcile_once(control, meanwhile, clock.now) == Outcome()
    assert requests(control)[0][6] == "open"
    assert reconcile(control, db, clock) == Outcome(matched=1)


# -- the whole path against the real ingest ------------------------------------------------------


def samples(first: int, last: int) -> list[dict]:
    return [make_sample(STREAM, seq, NOW - timedelta(hours=1) + timedelta(seconds=5 * seq)) for seq in range(first, last + 1)]


def accept(ingest: TestClient, clock: Clock, batch_id: str, first: int, last: int) -> dict:
    body = make_batch("uno-1", "dep-1", batch_id, clock.now - timedelta(seconds=1), samples(first, last))
    reply = ingest.post("/v1/telemetry/batches", content=body)
    assert reply.status_code == 200, reply.text
    return reply.json()


def counts(db: psycopg.Connection) -> tuple[int, int, int]:
    return (
        db.execute("SELECT count(DISTINCT seq) FROM telemetry_point").fetchone()[0],
        db.execute("SELECT count(*) FROM telemetry_point").fetchone()[0],
        db.execute("SELECT COALESCE(sum(sample_count), 0) FROM stream_watermark").fetchone()[0],
    )


def test_a_telemetry_store_restored_to_an_earlier_point_is_refilled_by_a_backfill_batch_without_duplicates(
    device, ingest, control, db, clock
):
    # The Pi sent six samples in two batches and was told both were accepted; the store came back from a backup
    # taken after the first.
    accept(ingest, clock, "batch-early", 0, 2)
    assert counts(db) == (3, 18, 3)

    outcomes = run_periods(device, control, db, clock, 6, 3)
    assert [o.opened for o in outcomes] == [0, 0, 1]
    assert requests(control)[0][1:6] == (STREAM, 0, 5, 6, 3)

    # The Pi hears of it in the next answer and resends seq 0..5 under a new batch id and the original keys.
    request = beat(device, clock, 6, backfill=[{"request_id": 1, "state": "queued", "resent": 0}])["backfill"][0]
    assert (request["from_seq"], request["to_seq"]) == (0, 5)
    receipt = accept(ingest, clock, "backfill-1-batch-1", request["from_seq"], request["to_seq"])
    assert receipt["record_count"] == 6
    assert counts(db) == (6, 36, 6)  # the three it still had are not stored twice

    clock.advance(PERIOD)
    beat(device, clock, 6, backfill=[{"request_id": 1, "state": "done", "resent": 6}])
    assert reconcile(control, db, clock) == Outcome(matched=1)
    assert requests(control)[0][6:] == ("closed", "matched")

    # Nothing further is asked, and a second resend of the same records changes nothing.
    accept(ingest, clock, "backfill-1-batch-2", 0, 5)
    assert counts(db) == (6, 36, 6)
    assert sum(o.opened for o in run_periods(device, control, db, clock, 6, 4)) == 0
