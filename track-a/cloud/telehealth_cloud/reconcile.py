"""Backfill comparison (cloud-design.md section 8): does the cloud hold what each Pi says it delivered?

Every Pi reports, per device, deployment and stream, how many samples it has had accepted. `stream_watermark` in
the telemetry store says how many the cloud holds of the same device, deployment and stream: the two counts cover
the same records, so the samples of an earlier deployment of a stream cannot hide what a later one lost. When the
Pi has more and stays ahead over two heartbeat periods (a restore from backup, a lost batch), a backfill request
for the stream's seq range is created in the control store; the next heartbeat answer hands it to the Pi, which
resends its history of that deployment as new batches under the original record keys (the unique indexes make the
ones the cloud still has a no-op). The request closes when the cloud has caught up (`matched`), or when the Pi
reports it resent everything and the cloud still holds less (`unmatched`: those records are not recoverable from
the Pi). It is `withdrawn` when there is nothing left to compare: the stream left the Pi's report, or the device is
no longer assigned in that deployment.

Only the Pi's delivered samples are compared, so batches in flight never look like a gap. A cloud that holds
more than the Pi is not a gap and asks for nothing.

The Pi's side is read before the telemetry store, never after: a Pi reports `done` only after the cloud accepted
what it resent, so a `done` that is read together with an older telemetry count would close the request as
`unmatched` though the cloud has caught up since. Read in this order, the cloud's count is at least as new as
everything the Pi had reported.

This is the one place that reads the telemetry store and writes the control store. One run at a time: a row lock
held for the transaction lets a second replica skip its turn. It is a row of `coordination_lock`, not an advisory
lock, because any role can take advisory locks and the dashboard role must not be able to hold this one.
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import psycopg

from telehealth_cloud.config import Settings

log = logging.getLogger("telehealth_cloud.reconcile")

_TURN = "SELECT 1 FROM coordination_lock WHERE name = 'reconcile' FOR NO KEY UPDATE SKIP LOCKED"
# A snapshot that long unseen is not evidence of anything: the Pi may be off, and cannot be asked.
FRESH_PERIODS = 3
# Heartbeat periods a mismatch must persist before a request is made.
PERSIST_PERIODS = 2

Key = tuple[str, str, str, str]  # reporter, device, deployment, stream

# Assigned now, by the C4 period [valid_from, valid_to): not merely "has no end", since an end may be scheduled and
# a start may be ahead. `{alias}` has reporter_id, device_id and deployment_id.
_ASSIGNED_NOW = """EXISTS (SELECT 1 FROM assignment a
                WHERE a.reporter_id = {alias}.reporter_id AND a.device_id = {alias}.device_id
                  AND a.deployment_id = {alias}.deployment_id
                  AND a.valid_from <= %(now)s AND (a.valid_to IS NULL OR %(now)s < a.valid_to))"""

# One statement, so a request, whether its Pi is current, whether the stream is still reported and whether it is
# still assigned are all one moment.
_OPEN_REQUESTS = f"""
SELECT r.request_id, r.reporter_id, r.device_id, r.deployment_id, r.stream_id, r.edge_state,
       COALESCE(p.last_seen_at >= %(now)s - make_interval(secs => p.heartbeat_period_s * %(fresh)s), false) AS fresh,
       EXISTS (SELECT 1 FROM presence_stream s
                WHERE s.reporter_id = r.reporter_id AND s.device_id = r.device_id
                  AND s.deployment_id = r.deployment_id AND s.stream_id = r.stream_id) AS reported,
       {_ASSIGNED_NOW.format(alias='r')} AS assigned
  FROM backfill_request r LEFT JOIN device_presence p USING (reporter_id)
 WHERE r.state = 'open'
"""

_FRESH_STREAMS = f"""
SELECT s.reporter_id, s.device_id, s.deployment_id, s.stream_id, s.first_seq, s.last_seq, s.delivered_count,
       s.mismatch_since, s.reported_at, p.heartbeat_period_s, {_ASSIGNED_NOW.format(alias='s')} AS assigned
  FROM presence_stream s JOIN device_presence p USING (reporter_id)
 WHERE p.last_seen_at >= %(now)s - make_interval(secs => p.heartbeat_period_s * %(fresh)s)
"""

# The latest decisive closure of each stream: what decides whether a known, unrecoverable gap is asked for again.
# A withdrawn request says nothing about the gap.
_LAST_CLOSED = """
SELECT DISTINCT ON (reporter_id, device_id, deployment_id, stream_id) reporter_id, device_id, deployment_id,
       stream_id, outcome, closed_edge_count - closed_cloud_count AS gap
  FROM backfill_request WHERE state = 'closed' AND outcome <> 'withdrawn'
 ORDER BY reporter_id, device_id, deployment_id, stream_id, request_id DESC
"""

_WATERMARKS = """
SELECT w.device_id, w.deployment_id, w.stream_id, w.sample_count
  FROM stream_watermark w
  JOIN unnest(%s::text[], %s::text[], %s::text[]) AS k(device_id, deployment_id, stream_id)
 USING (device_id, deployment_id, stream_id)
"""


@dataclass(frozen=True)
class Outcome:
    opened: int = 0
    matched: int = 0
    unmatched: int = 0
    withdrawn: int = 0
    skipped: bool = False  # another run held the lock


def reconcile_once(control: psycopg.Connection, telemetry: psycopg.Connection, now: datetime) -> Outcome:
    """One pass. `control` and `telemetry` are separate connections to the two stores."""
    with control.transaction():
        if control.execute(_TURN).fetchone() is None:
            return Outcome(skipped=True)
        # The Pi's side, all of it, before the telemetry store is read (module docstring).
        params = {"now": now, "fresh": FRESH_PERIODS}
        open_requests: dict[Key, tuple[int, str | None]] = {}
        withdrawn = 0
        for request_id, *key, edge_state, fresh, reported, assigned in control.execute(_OPEN_REQUESTS, params).fetchall():
            if not assigned or (fresh and not reported):
                _close(control, request_id, "withdrawn", None, None, now)
                withdrawn += 1
            else:
                open_requests[tuple(key)] = (request_id, edge_state)
        known_gaps = {tuple(r[:4]): r[5] for r in control.execute(_LAST_CLOSED) if r[4] == "unmatched"}
        streams = control.execute(_FRESH_STREAMS, params).fetchall()
        if not streams:
            return Outcome(withdrawn=withdrawn)
        marks = {
            (device, deployment, stream): count
            for device, deployment, stream, count in telemetry.execute(
                _WATERMARKS, ([row[1] for row in streams], [row[2] for row in streams], [row[3] for row in streams])
            ).fetchall()
        }

        opened = matched = unmatched = 0
        for (
            reporter_id, device_id, deployment_id, stream_id, first_seq, last_seq, delivered,
            mismatch_since, reported_at, period_s, assigned,
        ) in streams:
            key = (reporter_id, device_id, deployment_id, stream_id)
            cloud = marks.get(key[1:], 0)
            existing = open_requests.get(key)
            if existing is not None:
                request_id, edge_state = existing
                if cloud >= delivered:
                    _close(control, request_id, "matched", delivered, cloud, now)
                    matched += 1
                elif edge_state in ("done", "failed"):
                    _close(control, request_id, "unmatched", delivered, cloud, now)
                    unmatched += 1
                continue
            if cloud >= delivered or not assigned:
                if mismatch_since is not None:
                    _set_mismatch(control, key, None)
                continue
            if key in known_gaps and delivered - cloud <= known_gaps[key]:
                # Already asked for, and the Pi has nothing more to give: only a wider gap is news.
                continue
            since = mismatch_since or reported_at
            if mismatch_since is None:
                _set_mismatch(control, key, since)
            if reported_at - since >= timedelta(seconds=PERSIST_PERIODS * period_s):
                control.execute(
                    "INSERT INTO backfill_request (reporter_id, device_id, deployment_id, stream_id, from_seq, to_seq,"
                    " edge_count, cloud_count, created_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    (*key, first_seq, last_seq, delivered, cloud, now),
                )
                _set_mismatch(control, key, None)
                log.info(
                    "backfill requested for %s/%s/%s: the Pi delivered %d, the cloud holds %d",
                    device_id, deployment_id, stream_id, delivered, cloud,
                )
                opened += 1
    return Outcome(opened, matched, unmatched, withdrawn)


def _close(
    control: psycopg.Connection, request_id: int, outcome: str, edge_count: int | None, cloud_count: int | None, now: datetime
) -> None:
    control.execute(
        "UPDATE backfill_request SET state = 'closed', outcome = %s, closed_at = %s, closed_edge_count = %s,"
        " closed_cloud_count = %s WHERE request_id = %s",
        (outcome, now, edge_count, cloud_count, request_id),
    )
    log.info("backfill request %d closed: %s (Pi %s, cloud %s)", request_id, outcome, edge_count, cloud_count)


def _set_mismatch(control: psycopg.Connection, key: Key, since: datetime | None) -> None:
    control.execute(
        "UPDATE presence_stream SET mismatch_since = %s"
        " WHERE reporter_id = %s AND device_id = %s AND deployment_id = %s AND stream_id = %s",
        (since, *key),
    )


def run_loop(settings: Settings, interval_s: float, stop: threading.Event) -> None:
    """Compare every `interval_s` seconds until stopped. A store that is down skips the turn and is tried again."""
    while not stop.is_set():
        try:
            with (
                psycopg.connect(settings.control_database_url, autocommit=True) as control,
                psycopg.connect(settings.database_url, autocommit=True) as telemetry,
            ):
                outcome = reconcile_once(control, telemetry, datetime.now(UTC))
            if outcome.opened or outcome.matched or outcome.unmatched or outcome.withdrawn:
                log.info("reconcile: %s", outcome)
        except psycopg.Error as error:
            log.warning("reconcile skipped, a store is unavailable: %s", error)
        stop.wait(interval_s)
