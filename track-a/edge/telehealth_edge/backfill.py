"""Resending history the cloud lost (docs/track-a/edge-design.md "回補", cloud-design.md section 8).

The cloud's heartbeat answer lists open backfill requests: a deployment, a stream and a seq range. Each becomes a job here
(`backfill_jobs`, keyed by the cloud's request id, so one request is taken once). Every upload cycle the next
slice of each job's records is frozen into a new batch, within the configured records-per-minute budget, and
sent by the uplink like any other batch. Records keep the keys they were first sent under, so the cloud
recognises the ones it still has; the batch is new because the original one was already accepted.

What is resent: records of the requested deployment and stream, saved within the grace window with a trusted
time and whose queue row is gone (the cloud accepted them). Records saved while the Pi clock was untrusted
are not resent: the cloud keyed them by the time it first received them, so a resend would be a second copy,
not a restore. Events of the stream follow its samples.

A job is `done` when everything it froze was accepted, `failed` when one of its batches was quarantined, and is
dropped when the cloud stops listing the request. The heartbeat reports each job's state and resent count.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from . import outbox
from .clock import Clock, format_utc
from .store import Store

# The cloud's default backfill window. Older records may be from an ended assignment, and a single
# expired record would cause the cloud to reject the whole batch.
BACKFILL_GRACE = outbox.RETRY_WINDOW + timedelta(days=1)


@dataclass(frozen=True)
class Request:
    request_id: int
    device_id: str
    deployment_id: str
    stream_id: str
    from_seq: int
    to_seq: int


def register(store: Store, requests: list[Request]) -> None:
    """Take the cloud's open requests: new ones become queued jobs; jobs it no longer lists end."""
    with store.transaction():
        for request in requests:
            store.conn.execute(
                "INSERT OR IGNORE INTO backfill_jobs"
                " (request_id, device_id, deployment_id, stream_id, from_seq, to_seq, sample_cursor, state)"
                " VALUES (?,?,?,?,?,?,?, 'queued')",
                (
                    request.request_id, request.device_id, request.deployment_id, request.stream_id,
                    request.from_seq, request.to_seq, request.from_seq - 1,
                ),
            )
        listed = [request.request_id for request in requests]
        marks = ",".join("?" for _ in listed)
        # A job that already ended is forgotten once the cloud stops listing it; one still running is cancelled,
        # and forgotten the next time.
        store.conn.execute(
            f"DELETE FROM backfill_jobs WHERE state <> 'queued' AND request_id NOT IN ({marks})", listed
        )
        store.conn.execute(
            f"UPDATE backfill_jobs SET state = 'cancelled' WHERE state = 'queued' AND request_id NOT IN ({marks})", listed
        )


def progress(store: Store) -> list[dict[str, Any]]:
    """What the heartbeat reports: every job that is still running or has ended and not yet been dropped."""
    rows = store.conn.execute(
        "SELECT request_id, state, resent FROM backfill_jobs WHERE state <> 'cancelled' ORDER BY request_id"
    ).fetchall()
    return [{"request_id": row["request_id"], "state": row["state"], "resent": row["resent"]} for row in rows]


def freeze_due(store: Store, clock: Clock, records_budget: int, max_records: int) -> int:
    """Freeze the next slices without exceeding `records_budget` including already pending resends.

    Like every batch, these start their 7-day retry window when created, so none is made while the Pi clock is
    untrusted. Returns the number of batches made."""
    if not clock.synced() or records_budget <= 0:
        return 0
    pending = store.conn.execute(
        "SELECT COALESCE(SUM(record_count), 0) FROM uplink_batches"
        " WHERE backfill_request_id IS NOT NULL AND state = 'pending'"
    ).fetchone()[0]
    records_budget -= pending
    if records_budget <= 0:
        return 0
    cutoff = format_utc(clock.now() - BACKFILL_GRACE)
    made = 0
    jobs = store.conn.execute("SELECT request_id FROM backfill_jobs WHERE state = 'queued' AND frozen_all = 0 ORDER BY request_id").fetchall()
    for job in jobs:
        while records_budget > 0:
            used = _freeze_slice(store, clock, job["request_id"], min(records_budget, max_records), cutoff)
            if not used:
                break
            records_budget -= used
            made += 1
    return made


def _freeze_slice(store: Store, clock: Clock, request_id: int, limit: int, cutoff: str) -> int:
    with store.transaction():
        job = store.conn.execute("SELECT * FROM backfill_jobs WHERE request_id = ?", (request_id,)).fetchone()
        if job is None or job["state"] != "queued" or job["frozen_all"]:
            return 0
        if store.conn.execute(
            "SELECT 1 FROM uplink_batches WHERE backfill_request_id = ? AND state = 'quarantined'", (request_id,)
        ).fetchone():
            return 0  # settle() ends the job as failed
        candidates = _next_samples(store, job, limit, cutoff)
        is_samples = bool(candidates)
        if not is_samples:
            candidates = _next_events(store, job, limit, cutoff)
        if not candidates:
            store.conn.execute("UPDATE backfill_jobs SET frozen_all = 1 WHERE request_id = ?", (request_id,))
            return 0
        make = outbox.sample_record if is_samples else outbox.event_record
        records = [make(store, row["id"]) for row in candidates]
        outbox.insert_batch(store, clock, job["device_id"], job["deployment_id"], records, request_id)
        # A short slice exhausts its query; events follow samples.
        exhausted = len(records) < limit
        if is_samples:
            exhausted = exhausted and not _next_events(store, job, 1, cutoff)
            store.conn.execute("UPDATE backfill_jobs SET sample_cursor = ? WHERE request_id = ?", (candidates[-1]["seq"], request_id))
        else:
            store.conn.execute("UPDATE backfill_jobs SET event_cursor = ? WHERE request_id = ?", (candidates[-1]["id"], request_id))
        store.conn.execute(
            "UPDATE backfill_jobs SET resent = resent + ?, frozen_all = ? WHERE request_id = ?",
            (len(records), int(exhausted), request_id),
        )
        return len(records)


def _next_samples(store: Store, job: Any, limit: int, cutoff: str) -> list[Any]:
    return store.conn.execute(
        "SELECT s.id, s.seq FROM samples s"
        " WHERE s.device_id = ? AND s.stream_id = ? AND s.seq > ? AND s.seq <= ?"
        "   AND s.deployment_id = ? AND s.edge_received_at >= ?"
        "   AND NOT EXISTS (SELECT 1 FROM uplink_outbox o WHERE o.sample_row = s.id)"
        " ORDER BY s.seq LIMIT ?",
        (job["device_id"], job["stream_id"], job["sample_cursor"], job["to_seq"], job["deployment_id"], cutoff, limit),
    ).fetchall()


def _next_events(store: Store, job: Any, limit: int, cutoff: str) -> list[Any]:
    return store.conn.execute(
        "SELECT e.id FROM events e"
        " WHERE e.device_id = ? AND e.stream_id = ? AND e.id > ?"
        "   AND e.deployment_id = ? AND e.observed_at >= ?"
        "   AND NOT EXISTS (SELECT 1 FROM uplink_outbox o WHERE o.event_row = e.id)"
        " ORDER BY e.id LIMIT ?",
        (job["device_id"], job["stream_id"], job["event_cursor"], job["deployment_id"], cutoff, limit),
    ).fetchall()


def settle(store: Store) -> None:
    """End the jobs whose batches have all been answered: `done` when accepted, `failed` when one was quarantined."""
    with store.transaction():
        store.conn.execute(
            "UPDATE backfill_jobs SET state = 'failed' WHERE state = 'queued' AND EXISTS"
            " (SELECT 1 FROM uplink_batches b WHERE b.backfill_request_id = backfill_jobs.request_id AND b.state = 'quarantined')"
        )
        store.conn.execute(
            "UPDATE backfill_jobs SET state = 'done' WHERE state = 'queued' AND frozen_all = 1 AND NOT EXISTS"
            " (SELECT 1 FROM uplink_batches b WHERE b.backfill_request_id = backfill_jobs.request_id AND b.state = 'pending')"
        )
