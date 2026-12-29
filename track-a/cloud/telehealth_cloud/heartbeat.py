"""`POST /v1/heartbeat`: the Pi's observation snapshot in, its desired configuration and backfill requests out
(system-design.md "在線狀態與期望配置", cloud-design.md section 8).

`parse_snapshot` is pure. `record` runs in one control-store transaction and touches nothing else: the
Device API never opens the telemetry store, so a saturated telemetry write path cannot stop it.

A snapshot only counts when it is newer than the one on record. `last_seen_at` is our clock at entry; the Pi's
`sent_at` is used to order snapshots, and only when the Pi says its clock is synchronised and it is close to
ours. A Pi with a wrong clock is still seen, ordered by arrival.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from psycopg_pool import ConnectionPool

from telehealth_cloud import deviceconfig
from telehealth_cloud.authz import Grant
from telehealth_cloud.batch import (
    Rejection,
    field_identifier,
    field_integer,
    field_object,
    field_text,
    field_timestamp,
    schema_violation,
)

SCHEMA = "envhealth.heartbeat.v1"
MAX_BODY_BYTES = 64 * 1024
MAX_DEVICES = 16
MAX_STREAMS_PER_DEVICE = 32
MAX_BACKFILL_JOBS = 32
# Largest difference between the Pi's `sent_at` and our clock for which the Pi's time orders its snapshots.
MAX_CLOCK_SKEW = timedelta(minutes=5)
LINK_STATES = ("attached", "disconnected", "unknown")
BACKFILL_STATES = ("queued", "done", "failed")
# Requests handed to a Pi at once. The Pi works through them in order; the rest wait for the next heartbeat.
MAX_REQUESTS_PER_ANSWER = 8

# `device_presence.pending_batches` is a 32-bit column.
MAX_PENDING_BATCHES = 2**31 - 1


@dataclass(frozen=True)
class StreamReport:
    stream_id: str
    first_seq: int
    last_seq: int
    delivered_count: int
    untimed_count: int


@dataclass(frozen=True)
class DeviceReport:
    device_id: str
    deployment_id: str
    link_state: str
    observed_at: datetime | None
    last_received_at: datetime | None
    firmware_version: str | None
    sensor_revision: str | None
    streams: tuple[StreamReport, ...]

    def to_json(self) -> dict[str, Any]:
        """What presence keeps of the device; the stream counts live in `presence_stream`."""
        return {
            "device_id": self.device_id,
            "deployment_id": self.deployment_id,
            "link_state": self.link_state,
            "observed_at": _iso(self.observed_at),
            "last_received_at": _iso(self.last_received_at),
            "firmware_version": self.firmware_version,
            "sensor_revision": self.sensor_revision,
        }


@dataclass(frozen=True)
class BackfillProgress:
    request_id: int
    state: str
    resent: int


@dataclass(frozen=True)
class Snapshot:
    sent_at: datetime
    clock_synced: bool
    edge_version: str
    applied_config_version: str | None
    config_error: dict[str, str] | None
    certificate_not_after: datetime | None
    pending_batches: int
    oldest_pending_at: datetime | None
    devices: tuple[DeviceReport, ...]
    backfill: tuple[BackfillProgress, ...]


def parse_snapshot(body: bytes) -> Snapshot:
    if len(body) > MAX_BODY_BYTES:
        raise Rejection(413, "payload_too_large", f"body exceeds {MAX_BODY_BYTES} bytes")
    try:
        document = json.loads(body.decode("utf-8"), parse_constant=_reject_constant)
    except (UnicodeDecodeError, ValueError, RecursionError) as error:
        raise Rejection(422, "invalid_json", str(error)) from error
    root = field_object(document, "heartbeat")
    if root.get("schema") != SCHEMA:
        raise schema_violation(f"schema must be {SCHEMA!r}")
    sent_at = field_timestamp(root.get("sent_at"), "sent_at")
    if sent_at is None:
        raise schema_violation("sent_at is required")
    clock_synced = root.get("clock_synced")
    if not isinstance(clock_synced, bool):
        raise schema_violation("clock_synced must be true or false")

    applied = root.get("applied_config_version")
    error = root.get("config_error")
    return Snapshot(
        sent_at=sent_at,
        clock_synced=clock_synced,
        edge_version=field_text(root.get("edge_version"), "edge_version"),
        applied_config_version=None if applied is None else field_text(applied, "applied_config_version"),
        config_error=None if error is None else _config_error(error),
        certificate_not_after=field_timestamp(root.get("certificate_not_after"), "certificate_not_after"),
        pending_batches=field_integer(root.get("pending_batches"), "pending_batches", MAX_PENDING_BATCHES),
        oldest_pending_at=field_timestamp(root.get("oldest_pending_at"), "oldest_pending_at"),
        devices=tuple(_devices(root.get("devices"))),
        backfill=tuple(_backfill(root.get("backfill", []))),
    )


def _config_error(value: object) -> dict[str, str]:
    fields = field_object(value, "config_error")
    return {
        "config_version": field_text(fields.get("config_version"), "config_error.config_version"),
        "reason": field_text(fields.get("reason"), "config_error.reason"),
    }


def _devices(value: object) -> list[DeviceReport]:
    if not isinstance(value, list) or len(value) > MAX_DEVICES:
        raise schema_violation(f"devices must be an array of at most {MAX_DEVICES} entries")
    reports: list[DeviceReport] = []
    seen: set[str] = set()
    for index, entry in enumerate(value):
        where = f"devices[{index}]"
        fields = field_object(entry, where)
        device_id = field_identifier(fields, "device_id", where)
        if device_id in seen:
            raise schema_violation(f"{where}: device {device_id!r} appears twice")
        seen.add(device_id)
        link_state = fields.get("link_state")
        if link_state not in LINK_STATES:
            raise schema_violation(f"{where}.link_state must be one of {LINK_STATES}")
        reports.append(
            DeviceReport(
                device_id=device_id,
                deployment_id=field_identifier(fields, "deployment_id", where),
                link_state=link_state,
                observed_at=field_timestamp(fields.get("observed_at"), f"{where}.observed_at"),
                last_received_at=field_timestamp(fields.get("last_received_at"), f"{where}.last_received_at"),
                firmware_version=_optional_text(fields.get("firmware_version"), f"{where}.firmware_version"),
                sensor_revision=_optional_text(fields.get("sensor_revision"), f"{where}.sensor_revision"),
                streams=tuple(_streams(fields.get("streams"), where)),
            )
        )
    return reports


def _streams(value: object, where: str) -> list[StreamReport]:
    if not isinstance(value, list) or len(value) > MAX_STREAMS_PER_DEVICE:
        raise schema_violation(f"{where}.streams must be an array of at most {MAX_STREAMS_PER_DEVICE} entries")
    streams: list[StreamReport] = []
    seen: set[str] = set()
    for index, entry in enumerate(value):
        here = f"{where}.streams[{index}]"
        fields = field_object(entry, here)
        stream = StreamReport(
            stream_id=field_identifier(fields, "stream_id", here),
            first_seq=field_integer(fields.get("first_seq"), f"{here}.first_seq"),
            last_seq=field_integer(fields.get("last_seq"), f"{here}.last_seq"),
            delivered_count=field_integer(fields.get("delivered_count"), f"{here}.delivered_count"),
            untimed_count=field_integer(fields.get("untimed_count"), f"{here}.untimed_count"),
        )
        if stream.last_seq < stream.first_seq or stream.untimed_count > stream.delivered_count:
            raise schema_violation(f"{here}: inconsistent range or counts")
        if stream.stream_id in seen:
            raise schema_violation(f"{here}: stream {stream.stream_id!r} appears twice")
        seen.add(stream.stream_id)
        streams.append(stream)
    return streams


def _backfill(value: object) -> list[BackfillProgress]:
    if not isinstance(value, list) or len(value) > MAX_BACKFILL_JOBS:
        raise schema_violation(f"backfill must be an array of at most {MAX_BACKFILL_JOBS} entries")
    progress: list[BackfillProgress] = []
    for index, entry in enumerate(value):
        where = f"backfill[{index}]"
        fields = field_object(entry, where)
        state = fields.get("state")
        if state not in BACKFILL_STATES:
            raise schema_violation(f"{where}.state must be one of {BACKFILL_STATES}")
        progress.append(
            BackfillProgress(
                request_id=field_integer(fields.get("request_id"), f"{where}.request_id"),
                state=state,
                resent=field_integer(fields.get("resent"), f"{where}.resent"),
            )
        )
    return progress


def _optional_text(value: object, where: str) -> str | None:
    return None if value is None else field_text(value, where)


def _reject_constant(name: str) -> Any:
    raise ValueError(f"{name} is not valid JSON")


def _iso(moment: datetime | None) -> str | None:
    return None if moment is None else moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def ordering_time(snapshot: Snapshot, now: datetime) -> datetime:
    """The time that orders this snapshot against the others of the same Pi."""
    if snapshot.clock_synced and abs(snapshot.sent_at - now) <= MAX_CLOCK_SKEW:
        return snapshot.sent_at
    return now


def _assigned_now(grant: Grant, device_id: str, deployment_id: str, now: datetime) -> bool:
    windows = grant.windows.get((device_id, deployment_id), ())
    return any(start <= now and (end is None or now < end) for start, end in windows)


_UPSERT_PRESENCE = """
INSERT INTO device_presence (reporter_id, last_seen_at, sent_at, clock_synced, devices, pending_batches,
                             oldest_pending_at, applied_config_version, config_error, desired_config_version,
                             heartbeat_period_s, edge_version, certificate_not_after)
VALUES (%(reporter_id)s, %(now)s, %(sent_at)s, %(clock_synced)s, %(devices)s::jsonb, %(pending)s,
        %(oldest_pending_at)s, %(applied)s, %(config_error)s::jsonb, %(desired)s, %(period)s, %(edge_version)s,
        %(certificate_not_after)s)
ON CONFLICT (reporter_id) DO UPDATE SET
  last_seen_at = EXCLUDED.last_seen_at, sent_at = EXCLUDED.sent_at, clock_synced = EXCLUDED.clock_synced,
  devices = EXCLUDED.devices, pending_batches = EXCLUDED.pending_batches,
  oldest_pending_at = EXCLUDED.oldest_pending_at, applied_config_version = EXCLUDED.applied_config_version,
  config_error = EXCLUDED.config_error, desired_config_version = EXCLUDED.desired_config_version,
  heartbeat_period_s = EXCLUDED.heartbeat_period_s, edge_version = EXCLUDED.edge_version,
  certificate_not_after = EXCLUDED.certificate_not_after
WHERE device_presence.sent_at < EXCLUDED.sent_at
RETURNING 1
"""

# The streams the snapshot names replace what was on record; `mismatch_since` is the comparison job's and stays.
_UPSERT_STREAMS = """
INSERT INTO presence_stream (reporter_id, device_id, deployment_id, stream_id, first_seq, last_seq, delivered_count,
                             untimed_count, reported_at)
SELECT %(reporter_id)s::text, device_id, deployment_id, stream_id, first_seq, last_seq, delivered_count,
       untimed_count, %(now)s
  FROM unnest(%(device_ids)s::text[], %(deployment_ids)s::text[], %(stream_ids)s::text[], %(first_seqs)s::bigint[],
              %(last_seqs)s::bigint[], %(delivered)s::bigint[], %(untimed)s::bigint[])
       AS t(device_id, deployment_id, stream_id, first_seq, last_seq, delivered_count, untimed_count)
ON CONFLICT (reporter_id, device_id, deployment_id, stream_id) DO UPDATE SET
  first_seq = EXCLUDED.first_seq, last_seq = EXCLUDED.last_seq, delivered_count = EXCLUDED.delivered_count,
  untimed_count = EXCLUDED.untimed_count, reported_at = EXCLUDED.reported_at
"""

_DROP_STREAMS = """
DELETE FROM presence_stream
 WHERE reporter_id = %(reporter_id)s
   AND (device_id, deployment_id, stream_id) NOT IN
       (SELECT * FROM unnest(%(device_ids)s::text[], %(deployment_ids)s::text[], %(stream_ids)s::text[]))
"""

# Progress only moves forward: a delayed snapshot cannot turn a finished job back into a running one.
_PROGRESS = """
UPDATE backfill_request
   SET edge_state = %(state)s::text, edge_resent = %(resent)s,
       edge_done_at = CASE WHEN %(state)s IN ('done', 'failed') THEN COALESCE(edge_done_at, %(now)s) ELSE edge_done_at END
 WHERE request_id = %(request_id)s AND reporter_id = %(reporter_id)s AND state = 'open'
   AND (edge_state IS NULL OR edge_state = 'queued')
"""


def record(pool: ConnectionPool, grant: Grant, snapshot: Snapshot, now: datetime) -> dict[str, Any]:
    """Store the snapshot if it is the newest, and answer with what the Pi should run and do next."""
    reporter_id = grant.reporter_id
    kept = [d for d in snapshot.devices if _assigned_now(grant, d.device_id, d.deployment_id, now)]
    ignored = sorted({d.device_id for d in snapshot.devices} - {d.device_id for d in kept})
    streams = [(d.device_id, d.deployment_id, s) for d in kept for s in d.streams]
    with pool.connection() as conn, conn.transaction():
        config_version, settings = deviceconfig.resolve(conn, reporter_id)
        recorded = conn.execute(
            _UPSERT_PRESENCE,
            {
                "reporter_id": reporter_id,
                "now": now,
                "sent_at": ordering_time(snapshot, now),
                "clock_synced": snapshot.clock_synced,
                "devices": json.dumps([d.to_json() for d in kept]),
                "pending": snapshot.pending_batches,
                "oldest_pending_at": snapshot.oldest_pending_at,
                "applied": snapshot.applied_config_version,
                "config_error": None if snapshot.config_error is None else json.dumps(snapshot.config_error),
                "desired": config_version,
                "period": settings["heartbeat_period_s"],
                "edge_version": snapshot.edge_version,
                "certificate_not_after": snapshot.certificate_not_after,
            },
        ).fetchone() is not None
        if recorded:
            keys = {
                "reporter_id": reporter_id,
                "device_ids": [device for device, _, _ in streams],
                "deployment_ids": [deployment for _, deployment, _ in streams],
                "stream_ids": [s.stream_id for _, _, s in streams],
            }
            conn.execute(_DROP_STREAMS, keys)
            conn.execute(
                _UPSERT_STREAMS,
                keys
                | {
                    "now": now,
                    "first_seqs": [s.first_seq for _, _, s in streams],
                    "last_seqs": [s.last_seq for _, _, s in streams],
                    "delivered": [s.delivered_count for _, _, s in streams],
                    "untimed": [s.untimed_count for _, _, s in streams],
                },
            )
            for job in snapshot.backfill:
                conn.execute(
                    _PROGRESS,
                    {"state": job.state, "resent": job.resent, "now": now, "request_id": job.request_id, "reporter_id": reporter_id},
                )
        # Only what this Pi can still send: a request of a device that is no longer assigned in its deployment would
        # come back as a 403 and quarantine the batch, and it would hold one of the places in the answer.
        assigned = [pair for pair in grant.windows if _assigned_now(grant, *pair, now)]
        requests = conn.execute(
            "SELECT request_id, device_id, deployment_id, stream_id, from_seq, to_seq FROM backfill_request"
            " WHERE reporter_id = %(reporter_id)s AND state = 'open'"
            "   AND (device_id, deployment_id) IN (SELECT * FROM unnest(%(devices)s::text[], %(deployments)s::text[]))"
            " ORDER BY request_id LIMIT %(limit)s",
            {
                "reporter_id": reporter_id,
                "devices": [device for device, _ in assigned],
                "deployments": [deployment for _, deployment in assigned],
                "limit": MAX_REQUESTS_PER_ANSWER,
            },
        ).fetchall()
        if requests:
            conn.execute(
                "UPDATE backfill_request SET delivered_at = %s WHERE request_id = ANY(%s) AND delivered_at IS NULL",
                (now, [row[0] for row in requests]),
            )
    return {
        "status": "ok",
        "recorded": recorded,
        "server_time": _iso(now),
        "config": {"config_version": config_version, "settings": settings},
        "report_phase_s": deviceconfig.report_phase_s(reporter_id),
        "backfill": [
            {"request_id": rid, "device_id": device, "deployment_id": deployment, "stream_id": stream, "from_seq": first, "to_seq": last}
            for rid, device, deployment, stream, first, last in requests
        ],
        "ignored_devices": ignored,
    }
