"""Durable acceptance of one batch: the receipt, the records and everything derived from them
commit together or not at all (cloud-design.md section 4).

Two layers of de-duplication:

- batch layer: `batch_receipt`, keyed by (device_id, deployment_id, batch_id). A resend with the
  same digest gets the original receipt; another digest is `409 digest_conflict`.
- record layer: the unique indexes on `telemetry_point` and `device_event`. A record whose key
  exists must be identical to the stored one (a backfill is), otherwise the batch is
  `409 record_conflict` and rolled back.
"""

from __future__ import annotations

import gzip
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

import psycopg
from psycopg_pool import ConnectionPool

from telehealth_cloud.batch import Event, ParsedBatch, Rejection, Sample

Clock = Callable[[], datetime]


@dataclass(frozen=True)
class Receipt:
    device_id: str
    deployment_id: str
    batch_id: str
    batch_digest: str
    record_count: int
    accepted_at: datetime
    status: str = "accepted"

    def to_json(self) -> dict[str, object]:
        return {
            "status": self.status,
            "device_id": self.device_id,
            "deployment_id": self.deployment_id,
            "batch_id": self.batch_id,
            "batch_digest": self.batch_digest,
            "record_count": self.record_count,
            "accepted_at": self.accepted_at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        }


_POINTS_INCOMING = """
incoming AS (
  SELECT * FROM unnest(
    %(time_basis)s::text[], %(timeline_at)s::timestamptz[], %(stream_id)s::text[], %(seq)s::bigint[],
    %(metric_id)s::text[], %(value)s::float8[], %(quality)s::text[], %(error_code)s::text[],
    %(edge_received_at)s::timestamptz[], %(uptime_ms)s::bigint[], %(context_id)s::bigint[]
  ) AS t(time_basis, timeline_at, stream_id, seq, metric_id, value, quality, error_code,
         edge_received_at, uptime_ms, context_id)
)
"""

# One statement: the points, then what is derived from the rows that were really inserted.
_INSERT_POINTS = f"""
WITH {_POINTS_INCOMING},
inserted AS (
  INSERT INTO telemetry_point (device_id, deployment_id, time_basis, timeline_at, stream_id, seq, metric_id,
                               value, quality, error_code, edge_received_at, received_at, uptime_ms,
                               context_id, batch_id)
  SELECT %(device_id)s::text, %(deployment_id)s::text, time_basis, timeline_at, stream_id, seq, metric_id,
         value, quality, error_code, edge_received_at, %(received_at)s::timestamptz, uptime_ms,
         context_id, %(batch_id)s::text
  FROM incoming
  ON CONFLICT DO NOTHING
  RETURNING stream_id, seq, metric_id, timeline_at, time_basis, quality, value, edge_received_at
),
latest AS (
  -- Only a newer valid reading moves the overview; a late batch never moves it backwards.
  INSERT INTO latest_metric (device_id, deployment_id, metric_id, timeline_at, stream_id, seq, value)
  SELECT DISTINCT ON (metric_id) %(device_id)s::text, %(deployment_id)s::text, metric_id, timeline_at,
         stream_id, seq, value
  FROM inserted
  WHERE time_basis = 'edge_received' AND quality = 'valid'
  ORDER BY metric_id, timeline_at DESC, stream_id DESC, seq DESC
  ON CONFLICT (device_id, deployment_id, metric_id) DO UPDATE
    SET timeline_at = EXCLUDED.timeline_at, stream_id = EXCLUDED.stream_id,
        seq = EXCLUDED.seq, value = EXCLUDED.value
    WHERE (latest_metric.timeline_at, latest_metric.stream_id, latest_metric.seq)
        < (EXCLUDED.timeline_at, EXCLUDED.stream_id, EXCLUDED.seq)
),
watermark AS (
  INSERT INTO stream_watermark (device_id, deployment_id, stream_id, sample_count, min_seq, max_seq)
  SELECT %(device_id)s::text, %(deployment_id)s::text, stream_id, count(DISTINCT seq), min(seq), max(seq)
  FROM inserted GROUP BY stream_id
  ON CONFLICT (device_id, deployment_id, stream_id) DO UPDATE
    SET sample_count = stream_watermark.sample_count + EXCLUDED.sample_count,
        min_seq = LEAST(stream_watermark.min_seq, EXCLUDED.min_seq),
        max_seq = GREATEST(stream_watermark.max_seq, EXCLUDED.max_seq)
),
batch_stats AS (
  -- What the ingest dashboard reads instead of scanning `telemetry_point` on `received_at`: the batch's own rows.
  INSERT INTO ingest_batch (received_at, device_id, deployment_id, point_count, invalid_count,
                            latency_n, latency_sum_s, latency_max_s)
  SELECT %(received_at)s::timestamptz, %(device_id)s::text, %(deployment_id)s::text,
         count(*), count(*) FILTER (WHERE quality <> 'valid'),
         count(edge_received_at),
         COALESCE(sum(extract(epoch FROM %(received_at)s::timestamptz - edge_received_at)), 0),
         max(extract(epoch FROM %(received_at)s::timestamptz - edge_received_at))
  FROM inserted HAVING count(*) > 0
)
-- Second column: samples that got only some of their metrics inserted. Such a sample already exists
-- with another metric set, which the verify query cannot see once the stored set has grown to match.
SELECT count(*),
       (SELECT count(*)
          FROM (SELECT stream_id, seq, timeline_at, count(*) AS n FROM inserted GROUP BY 1, 2, 3) s
          JOIN (SELECT stream_id, seq, timeline_at, count(*) AS n FROM incoming GROUP BY 1, 2, 3) i
         USING (stream_id, seq, timeline_at)
         WHERE s.n <> i.n)
  FROM inserted
"""

# Run after the insert, so it also sees rows that a concurrent transaction committed meanwhile.
# Counts incoming rows that are absent or differ from the stored row, and samples whose metric set
# differs from the stored one. The server's received_at and the batch id are not compared.
_VERIFY_POINTS = f"""
WITH {_POINTS_INCOMING}
SELECT
  (SELECT count(*) FROM incoming i
     LEFT JOIN telemetry_point p
       ON p.device_id = %(device_id)s::text AND p.stream_id = i.stream_id AND p.seq = i.seq
      AND p.metric_id = i.metric_id AND p.timeline_at = i.timeline_at
    WHERE p.device_id IS NULL
       OR (p.deployment_id, p.time_basis, p.value, p.quality, p.error_code, p.edge_received_at,
           p.uptime_ms, p.context_id)
          IS DISTINCT FROM
          (%(deployment_id)s::text, i.time_basis, i.value, i.quality, i.error_code, i.edge_received_at,
           i.uptime_ms, i.context_id)),
  (SELECT count(*) FROM (SELECT stream_id, seq, timeline_at, count(*) AS n FROM incoming GROUP BY 1, 2, 3) s
    WHERE s.n <> (SELECT count(*) FROM telemetry_point p
                   WHERE p.device_id = %(device_id)s::text AND p.stream_id = s.stream_id
                     AND p.seq = s.seq AND p.timeline_at = s.timeline_at))
"""

_EVENTS_INCOMING = """
incoming AS (
  SELECT * FROM unnest(
    %(event_id)s::text[], %(event_type)s::text[], %(stream_id)s::text[], %(time_basis)s::text[],
    %(timeline_at)s::timestamptz[], %(observed_at)s::timestamptz[], %(time_quality)s::text[], %(detail)s::jsonb[]
  ) AS t(event_id, event_type, stream_id, time_basis, timeline_at, observed_at, time_quality, detail)
)
"""

_INSERT_EVENTS = f"""
WITH {_EVENTS_INCOMING}
INSERT INTO device_event (device_id, deployment_id, event_id, event_type, stream_id, time_basis, timeline_at,
                          observed_at, time_quality, detail, received_at, batch_id)
SELECT %(device_id)s::text, %(deployment_id)s::text, event_id, event_type, stream_id, time_basis, timeline_at,
       observed_at, time_quality, detail, %(received_at)s::timestamptz, %(batch_id)s::text
FROM incoming
ON CONFLICT DO NOTHING
"""

_VERIFY_EVENTS = f"""
WITH {_EVENTS_INCOMING}
SELECT count(*) FROM incoming i
  LEFT JOIN device_event e
    ON e.device_id = %(device_id)s::text AND e.event_id = i.event_id AND e.timeline_at = i.timeline_at
 WHERE e.device_id IS NULL
    OR (e.deployment_id, e.event_type, e.stream_id, e.time_basis, e.observed_at, e.time_quality, e.detail)
       IS DISTINCT FROM
       (%(deployment_id)s::text, i.event_type, i.stream_id, i.time_basis, i.observed_at, i.time_quality, i.detail)
"""


def _utcnow() -> datetime:
    return datetime.now(UTC)


class Store:
    def __init__(self, pool: ConnectionPool, clock: Clock = _utcnow) -> None:
        self._pool = pool
        self._clock = clock

    def accept(self, batch: ParsedBatch) -> Receipt:
        """Return when the batch is durably committed; raise `Rejection` when it must not be stored.

        Database errors propagate untouched: the connection is rolled back, nothing was acknowledged,
        and the caller turns them into 503 so the Pi resends the same bytes.
        """
        now = self._clock()
        with self._pool.connection() as conn:
            with conn.transaction():
                receipt = self._accept_in_transaction(conn, batch, now)
        return receipt

    def _accept_in_transaction(self, conn: psycopg.Connection, batch: ParsedBatch, now: datetime) -> Receipt:
        # Resends of one batch queue here, so the loser reads the winner's committed receipt. A row lock, not an
        # advisory lock: any role can take advisory locks, and the dashboard role must not be able to hold this one.
        conn.execute(
            "SELECT 1 FROM batch_lock WHERE slot = hashtextextended(%s, 0) & 1023 FOR NO KEY UPDATE",
            (f"{batch.device_id}\x1f{batch.deployment_id}\x1f{batch.batch_id}",),
        )
        existing = conn.execute(
            "SELECT batch_digest, record_count, accepted_at FROM batch_receipt"
            " WHERE device_id = %s AND deployment_id = %s AND batch_id = %s LIMIT 1",
            (batch.device_id, batch.deployment_id, batch.batch_id),
        ).fetchone()
        if existing is not None:
            digest, record_count, accepted_at = existing
            if digest != batch.digest:
                raise Rejection(409, "digest_conflict", f"batch {batch.batch_id!r} was accepted with other content")
            return self._receipt(batch, record_count, accepted_at)

        _require_known_metrics(conn, batch)
        context_ids = {
            triple: _context_id(conn, *triple)
            for triple in {(s.firmware_version, s.sensor_revision, s.config_version) for s in batch.samples}
        }
        conn.execute(
            "INSERT INTO batch_receipt (device_id, deployment_id, batch_id, batch_created_at, batch_digest,"
            " status, record_count, accepted_at) VALUES (%s, %s, %s, %s, %s, 'accepted', %s, %s)",
            (
                batch.device_id,
                batch.deployment_id,
                batch.batch_id,
                batch.batch_created_at,
                batch.digest,
                batch.record_count,
                now,
            ),
        )
        common = {
            "device_id": batch.device_id,
            "deployment_id": batch.deployment_id,
            "batch_id": batch.batch_id,
            "received_at": now,
        }
        if batch.samples:
            _write_points(conn, common, batch.samples, context_ids, now)
        if batch.events:
            _write_events(conn, common, batch.events, now)
        conn.execute(
            "INSERT INTO batch_payload (received_at, device_id, deployment_id, batch_id, batch_digest, payload_gzip)"
            " VALUES (%s, %s, %s, %s, %s, %s)",
            (now, batch.device_id, batch.deployment_id, batch.batch_id, batch.digest, gzip.compress(batch.raw, mtime=0)),
        )
        conn.execute(
            "INSERT INTO rule_outbox (device_id, deployment_id, batch_id, received_at) VALUES (%s, %s, %s, %s)",
            (batch.device_id, batch.deployment_id, batch.batch_id, now),
        )
        return self._receipt(batch, batch.record_count, now)

    @staticmethod
    def _receipt(batch: ParsedBatch, record_count: int, accepted_at: datetime) -> Receipt:
        return Receipt(batch.device_id, batch.deployment_id, batch.batch_id, batch.digest, record_count, accepted_at)


def _require_known_metrics(conn: psycopg.Connection, batch: ParsedBatch) -> None:
    known = {row[0] for row in conn.execute("SELECT metric_id FROM metric_catalog")}
    for sample in batch.samples:
        for metric in sample.metrics:
            if metric.metric_id not in known:
                raise Rejection(422, "unknown_metric", f"{metric.metric_id!r} is not in metric_catalog")


def _context_id(conn: psycopg.Connection, firmware: str, sensor: str, config: str) -> int:
    select = (
        "SELECT context_id FROM sample_context"
        " WHERE firmware_version = %s AND sensor_revision = %s AND config_version = %s"
    )
    row = conn.execute(select, (firmware, sensor, config)).fetchone()
    if row is None:
        row = conn.execute(
            "INSERT INTO sample_context (firmware_version, sensor_revision, config_version)"
            " VALUES (%s, %s, %s) ON CONFLICT DO NOTHING RETURNING context_id",
            (firmware, sensor, config),
        ).fetchone()
    if row is None:  # a concurrent batch inserted it between the two statements
        row = conn.execute(select, (firmware, sensor, config)).fetchone()
    assert row is not None
    return row[0]


def _write_points(
    conn: psycopg.Connection,
    common: dict[str, object],
    samples: tuple[Sample, ...],
    context_ids: dict[tuple[str, str, str], int],
    now: datetime,
) -> None:
    columns: dict[str, list[object]] = {
        name: []
        for name in (
            "time_basis", "timeline_at", "stream_id", "seq", "metric_id", "value", "quality",
            "error_code", "edge_received_at", "uptime_ms", "context_id",
        )
    }  # fmt: skip
    for sample in samples:
        # Pi time when the Pi had a trusted clock, the batch's first acceptance otherwise.
        basis, timeline_at = ("edge_received", sample.edge_received_at) if sample.edge_received_at else ("cloud_received", now)
        context_id = context_ids[(sample.firmware_version, sample.sensor_revision, sample.config_version)]
        for metric in sample.metrics:
            for name, value in (
                ("time_basis", basis), ("timeline_at", timeline_at), ("stream_id", sample.stream_id),
                ("seq", sample.seq), ("metric_id", metric.metric_id), ("value", metric.value),
                ("quality", metric.quality), ("error_code", metric.error_code),
                ("edge_received_at", sample.edge_received_at), ("uptime_ms", sample.uptime_ms),
                ("context_id", context_id),
            ):  # fmt: skip
                columns[name].append(value)
    params = {**common, **columns}
    row = conn.execute(_INSERT_POINTS, params).fetchone()
    assert row is not None
    inserted, partial_samples = row
    if partial_samples:
        raise Rejection(409, "record_conflict", "a sample key already holds another metric set")
    if inserted == len(columns["seq"]):
        return  # every row is new: nothing existed to disagree with
    differing, metric_set_differs = conn.execute(_VERIFY_POINTS, params).fetchone() or (0, 0)
    if differing or metric_set_differs:
        raise Rejection(409, "record_conflict", "a sample key already holds different content")


def _write_events(conn: psycopg.Connection, common: dict[str, object], events: tuple[Event, ...], now: datetime) -> None:
    params = {
        **common,
        "event_id": [e.event_id for e in events],
        "event_type": [e.event_type for e in events],
        "stream_id": [e.stream_id for e in events],
        "time_basis": ["edge_received" if e.observed_at else "cloud_received" for e in events],
        "timeline_at": [e.observed_at or now for e in events],
        "observed_at": [e.observed_at for e in events],
        "time_quality": [e.time_quality for e in events],
        "detail": [e.detail for e in events],
    }
    conn.execute(_INSERT_EVENTS, params)
    row = conn.execute(_VERIFY_EVENTS, params).fetchone()
    if row and row[0]:
        raise Rejection(409, "record_conflict", "an event key already holds different content")
