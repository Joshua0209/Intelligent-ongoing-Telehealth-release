"""Freezes saved records into cloud batches and keeps each batch's delivery state. No network.

Contract: docs/track-a/system-design.md, "樣本、事件與時間" and "交付確認與失敗".

- A record is queued (`uplink_outbox`) by the transaction that saved it, so a record is never
  saved without being queued, nor queued without being saved.
- Freezing turns queued records into one batch: the JSON bytes and their SHA-256 are written once
  and never rebuilt, so a resend is byte-identical and the cloud can tell a resend from a conflict.
  Every record belongs to one batch; a batch holds one device and one deployment.
- A batch leaves the queue only when the cloud accepted it (the queued rows are then deleted and
  the body dropped) or when it is quarantined, which keeps everything and stops sending.
- Samples and events stay in their own tables either way: local history is never deleted here.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from .clock import Clock
from .store import Store

SCHEMA = "envhealth.batch.v1"
# Batches the cloud has not accepted this long after creation are quarantined, not renumbered.
RETRY_WINDOW = timedelta(days=7)
# A stream opened without a boot line has no firmware metadata; the contract requires the fields.
UNKNOWN = "unknown"

_TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


@dataclass(frozen=True)
class PendingBatch:
    batch_no: int
    batch_id: str
    device_id: str
    deployment_id: str
    batch_created_at: str
    record_count: int
    body: bytes
    digest: str
    backfill_request_id: int | None

    @property
    def created(self) -> datetime:
        return datetime.strptime(self.batch_created_at, _TIME_FORMAT).replace(tzinfo=UTC)


def freeze_json(document: dict[str, Any]) -> bytes:
    """The one serialisation of a batch."""
    return json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def freeze_due(store: Store, clock: Clock, max_records: int) -> int:
    """Freeze every queued record that is not in a batch yet. Returns the number of batches made.

    `batch_created_at` starts the 7-day retry window, so no batch is made while the Pi clock is
    untrusted; the records wait in the queue and are frozen once it is synchronised.
    """
    if not clock.synced():
        return 0
    made = 0
    groups = store.conn.execute(
        "SELECT device_id, deployment_id FROM uplink_outbox WHERE batch_id IS NULL"
        " GROUP BY device_id, deployment_id ORDER BY MIN(id)"
    ).fetchall()
    for device_id, deployment_id in groups:
        while _freeze_one(store, clock, device_id, deployment_id, max_records):
            made += 1
    return made


def _freeze_one(store: Store, clock: Clock, device_id: str, deployment_id: str, max_records: int) -> bool:
    with store.transaction():
        queued = store.conn.execute(
            "SELECT id, sample_row, event_row FROM uplink_outbox"
            " WHERE batch_id IS NULL AND device_id = ? AND deployment_id = ? ORDER BY id LIMIT ?",
            (device_id, deployment_id, max_records),
        ).fetchall()
        if not queued:
            return False
        records = [
            sample_record(store, row["sample_row"]) if row["sample_row"] is not None else event_record(store, row["event_row"])
            for row in queued
        ]
        batch_id = insert_batch(store, clock, device_id, deployment_id, records)
        store.conn.executemany(
            "UPDATE uplink_outbox SET batch_id = ? WHERE id = ?", [(batch_id, row["id"]) for row in queued]
        )
    return True


def insert_batch(
    store: Store,
    clock: Clock,
    device_id: str,
    deployment_id: str,
    records: list[dict[str, Any]],
    backfill_request_id: int | None = None,
) -> str:
    """Freeze `records` into a pending batch and return its id. Runs inside the caller's transaction.

    `backfill_request_id` marks a batch that resends history at the cloud's request; it has no queue rows."""
    created = clock.now().astimezone(UTC)
    # A migration can discard pending resends; do not reuse a number already exposed to the cloud.
    number = store.conn.execute(
        "SELECT COALESCE((SELECT seq FROM sqlite_sequence WHERE name = 'uplink_batches'), 0) + 1"
    ).fetchone()[0]
    # The timestamp keeps ids unique if the database file is ever replaced for the same deployment.
    batch_id = f"batch-{created:%Y%m%dT%H%M%SZ}-{number:06d}"
    created_text = created.strftime(_TIME_FORMAT)
    body = freeze_json(
        {
            "schema": SCHEMA,
            "device_id": device_id,
            "deployment_id": deployment_id,
            "batch_id": batch_id,
            "batch_created_at": created_text,
            "records": records,
        }
    )
    store.conn.execute(
        "INSERT INTO uplink_batches (batch_no, batch_id, device_id, deployment_id, batch_created_at,"
        " record_count, body, digest, state, backfill_request_id) VALUES (?,?,?,?,?,?,?,?, 'pending', ?)",
        (number, batch_id, device_id, deployment_id, created_text, len(records), body, hashlib.sha256(body).hexdigest(), backfill_request_id),
    )
    return batch_id


def sample_record(store: Store, sample_id: int) -> dict[str, Any]:
    row = store.conn.execute("SELECT * FROM samples WHERE id = ?", (sample_id,)).fetchone()

    def metric(name: str) -> dict[str, Any]:
        # A failed read is `missing` with a null value; the Pi does not learn why, so no error_code.
        return {"value": row[name], "quality": row[_QUALITY[name]]}

    return {
        "kind": "sample",
        "stream_id": row["stream_id"],
        "seq": row["seq"],
        "uptime_ms": row["uptime_ms"],
        "edge_received_at": row["edge_received_at"],
        "firmware_version": row["firmware_version"] or UNKNOWN,
        "sensor_revision": row["sensor_revision"] or UNKNOWN,
        "config_version": row["config_version"] or UNKNOWN,
        # A metric the line did not carry (quality NULL) is left out: sending it as `missing` would
        # report a failed sensor on firmware that never had one.
        "metrics": {name: metric(name) for name, quality in _QUALITY.items() if row[quality] is not None},
    }


_QUALITY = {
    "temp_c": "temp_quality",
    "rh_pct": "rh_quality",
    "light_raw": "light_quality",
    "dust_raw": "dust_quality",
    "co_raw": "co_quality",
    "sound_raw": "sound_quality",
}


def event_record(store: Store, event_row: int) -> dict[str, Any]:
    row = store.conn.execute("SELECT * FROM events WHERE id = ?", (event_row,)).fetchone()
    return {
        "kind": "event",
        "event_id": f"event-{row['id']}",
        "event_type": row["event_type"],
        "stream_id": row["stream_id"],
        "observed_at": row["observed_at"],
        "time_quality": row["time_quality"],
        "detail": json.loads(row["detail"]),
    }


def next_pending(store: Store, after_batch_no: int) -> PendingBatch | None:
    """The oldest pending batch numbered above `after_batch_no`, body included. One at a time keeps
    a large backlog out of memory."""
    row = store.conn.execute(
        "SELECT batch_no, batch_id, device_id, deployment_id, batch_created_at, record_count, body, digest, backfill_request_id"
        " FROM uplink_batches WHERE state = 'pending' AND batch_no > ? ORDER BY batch_no LIMIT 1",
        (after_batch_no,),
    ).fetchone()
    return PendingBatch(**{key: row[key] for key in row.keys()}) if row else None


def record_attempt(store: Store, batch_id: str, status: int | None, error: str | None) -> None:
    with store.transaction():
        store.conn.execute(
            "UPDATE uplink_batches SET attempts = attempts + 1, last_status = ?, last_error = ? WHERE batch_id = ?",
            (status, error, batch_id),
        )


def mark_accepted(store: Store, batch_id: str, receipt: dict[str, Any]) -> None:
    """The cloud holds the batch: clear its queue rows and the frozen body, keep the receipt."""
    with store.transaction():
        store.conn.execute("DELETE FROM uplink_outbox WHERE batch_id = ?", (batch_id,))
        store.conn.execute(
            "UPDATE uplink_batches SET state = 'accepted', body = NULL, attempts = attempts + 1,"
            " last_status = 200, last_error = NULL, accepted_at = ?, receipt = ? WHERE batch_id = ?",
            (receipt.get("accepted_at"), json.dumps(receipt, sort_keys=True), batch_id),
        )


def quarantine(store: Store, batch_id: str, reason: str, status: int | None, detail: str | None) -> None:
    """Stop sending and clear nothing: the queue rows and the body stay for inspection."""
    with store.transaction():
        store.conn.execute(
            "UPDATE uplink_batches SET state = 'quarantined', quarantine_reason = ?, last_status = ?,"
            " last_error = ?, attempts = attempts + ? WHERE batch_id = ?",
            (reason, status, detail, 0 if status is None else 1, batch_id),
        )
