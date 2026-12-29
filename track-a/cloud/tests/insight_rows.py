"""Placing single rows in a telemetry store by hand, for tests whose answer is a number worked out from those rows."""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta

import psycopg


def put_pi(conn: psycopg.Connection, device: str, at: datetime, metric: str, value: float | None, *,
           basis: str = "edge_received", quality: str = "valid", seq: int = 0) -> None:
    conn.execute(
        "INSERT INTO telemetry_point (device_id, deployment_id, time_basis, timeline_at, stream_id, seq, metric_id, value,"
        " quality, edge_received_at, received_at, uptime_ms, context_id, batch_id)"
        " VALUES (%s, 'dep-pi', %s, %s, 's1', %s, %s, %s, %s, %s, %s, 0, 1, 'b')",
        (device, basis, at, seq, metric, value, quality, at, at),
    )


def link(conn: psycopg.Connection, user: str, participant: str, valid_from: datetime, valid_to: datetime | None = None) -> None:
    conn.execute("INSERT INTO wearable_link VALUES ('garmin', %s, %s, 'dep-watch', %s, %s)", (user, participant, valid_from, valid_to))


def put_watch(conn: psycopg.Connection, user: str, metric: str, at: datetime, value: float | None, *,
              quality: str = "valid", span: int = 0) -> None:
    conn.execute(
        "INSERT INTO wearable_sample (source, source_user_id, metric_id, sample_at, value, quality, span_s, summary_type,"
        " summary_start, summary_variant) VALUES ('garmin', %s, %s, %s, %s, %s, %s, 'dailies', %s, '')",
        (user, metric, at, value, quality, span, at),
    )


def put_sleep(conn: psycopg.Connection, user: str, start: datetime, hours: float, day: date, score: int | None) -> None:
    record = json.dumps({"overallSleepScore": {"value": score}} if score is not None else {})
    conn.execute(
        "INSERT INTO wearable_summary VALUES ('garmin', %s, 'sleeps', %s, '', %s, %s, %s, 'd', %s)",
        (user, start, int(hours * 3600), day, record, start + timedelta(hours=hours)),
    )
