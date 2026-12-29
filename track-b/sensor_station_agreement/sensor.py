"""Sensor side: five-minute buckets from the telemetry store and the windows that line them up with station stamps."""
from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass

import numpy as np

SOURCE_TABLE = "insight_pi_5m"
METRICS = ("temp_c", "rh_pct")
BUCKET_SECONDS = 300
COLUMNS = ("device_id", "metric_id", "bucket_epoch", "value_sum", "value_n", "n")
READER_PASSWORD_ENV = "TELEHEALTH_READER_PASSWORD"
LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")
BURST_SAMPLES_PER_HOUR = 1080  # 1.5 x the nominal 720 samples an hour at a 5 s interval

QUERY = f"""
SELECT device_id, metric_id, extract(epoch FROM bucket)::bigint, value_sum, value_n, n
  FROM {SOURCE_TABLE}
 WHERE device_id = ANY(%s) AND metric_id = ANY(%s)
   AND bucket >= to_timestamp(%s) AND bucket < to_timestamp(%s)
 ORDER BY device_id, metric_id, bucket
"""


@dataclass(frozen=True)
class Window:
    """Buckets that stand for the station stamp ``t``: starts ``t + offset_s`` onward, ``buckets`` of them."""

    name: str
    offset_s: int
    buckets: int
    min_buckets: int
    min_samples: int


PRIMARY = Window("primary", -300, 2, 2, 24)
HOURLY = Window("s1", -1800, 12, 9, 144)

# device_id -> metric_id -> bucket start epoch -> (value_sum, value_n, n)
Buckets = dict[str, dict[str, dict[int, tuple[float, int, int]]]]


def connect(host: str, port: int, dbname: str, user: str, password: str):
    """Read-only connection. TLS is required unless the host is loopback (the SSM port-forward)."""
    import psycopg  # imported here so the pure analysis and its tests need no database driver

    connection = psycopg.connect(host=host, port=port, dbname=dbname, user=user, password=password,
                                 sslmode="prefer" if host in LOOPBACK_HOSTS else "require", connect_timeout=20,
                                 options="-c default_transaction_read_only=on")
    connection.read_only = True
    return connection


def fetch_rows(connection, devices: Sequence[str], start_epoch: int, end_epoch: int) -> list[list]:
    """Rows of ``COLUMNS`` for the devices and metrics in ``[start_epoch, end_epoch)``."""
    with connection.cursor() as cursor:
        cursor.execute(QUERY, (list(devices), list(METRICS), start_epoch, end_epoch))
        return [[str(d), str(m), int(b), None if s is None else float(s), int(vn), int(n)]
                for d, m, b, s, vn, n in cursor.fetchall()]


def snapshot_payload(rows: list[list], devices: Sequence[str], start_epoch: int, end_epoch: int) -> dict:
    return {"source": SOURCE_TABLE, "metrics": list(METRICS), "devices": list(devices),
            "start_epoch": start_epoch, "end_epoch": end_epoch, "columns": list(COLUMNS), "rows": rows}


def load_buckets(payload: dict) -> Buckets:
    if payload.get("source") != SOURCE_TABLE or tuple(payload.get("columns", ())) != COLUMNS:
        raise ValueError("Unexpected sensor snapshot layout")
    out: Buckets = {}
    for device, metric, bucket, value_sum, value_n, n in payload["rows"]:
        if metric not in METRICS or bucket % BUCKET_SECONDS:
            raise ValueError("Sensor snapshot holds an unknown metric or a misaligned bucket")
        slot = out.setdefault(device, {}).setdefault(metric, {})
        if bucket in slot:
            raise ValueError("Duplicate sensor bucket in snapshot")
        slot[bucket] = (value_sum, value_n, n)
    return out


def window_value(buckets: dict[int, tuple[float, int, int]], stamp: int, window: Window) -> tuple[float | None, int]:
    """Weighted mean of the window's buckets and the total sample count ``n``; ``None`` when coverage is short."""
    present = samples = total = 0
    value_sum = 0.0
    for k in range(window.buckets):
        row = buckets.get(stamp + window.offset_s + k * BUCKET_SECONDS)
        if row is None:
            continue
        total += row[2]
        if row[1] > 0 and row[0] is not None:
            present += 1
            samples += row[1]
            value_sum += row[0]
    if present < window.min_buckets or samples < window.min_samples:
        return None, total
    return value_sum / samples, total


def window_series(metric_buckets: dict[int, tuple[float, int, int]], stamps: Iterable[int], window: Window):
    """(values, totals) over ``stamps``; ``values`` is NaN where the window lacks coverage."""
    pairs = [window_value(metric_buckets, stamp, window) for stamp in stamps]
    values = np.array([np.nan if v is None else v for v, _ in pairs], dtype=float)
    return values, np.array([t for _, t in pairs], dtype=float)
