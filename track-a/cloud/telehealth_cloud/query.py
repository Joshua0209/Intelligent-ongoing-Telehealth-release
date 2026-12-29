"""Read model of the Query API (cloud-design.md section 6): what a tenant's bearer token may read.

No HTTP here. Each function takes the pools it needs and returns plain JSON-ready data, or raises
`Rejection`. A token names one tenant; a device or deployment of another tenant is answered 404, the same as
one that does not exist, so the answer never confirms that another tenant's ids exist.

Buckets are computed from raw rows at query time (there are no continuous aggregates); raw rows are kept 30
days. A bucket without a valid reading has no average, and a bucket without rows is absent: nothing is ever
filled with zero.
"""

from __future__ import annotations

import base64
import json
import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
from psycopg_pool import ConnectionPool

from telehealth_cloud.batch import Rejection
from telehealth_cloud.registry import hash_token
from telehealth_cloud.store import Clock

DEFAULT_WINDOW = timedelta(hours=24)
MAX_WINDOW = timedelta(days=31)
MAX_POINTS_PER_SERIES = 1200
MIN_POINTS_PER_SERIES = 100
MAX_POINTS_PER_REQUEST = 6000
# Bucket widths in seconds, finest first. A one-day bucket over the longest window is 32 points.
BUCKET_WIDTHS_S = (60, 300, 900, 3600, 21600, 86400)
# A Pi or UNO whose last report is older than this many heartbeat periods is not shown as online or attached.
STALE_AFTER_PERIODS = 3
STATEMENT_TIMEOUT_MS = 5000
MAX_PAGE = 500
DEFAULT_PAGE = 100

TIME_BASES = ("edge_received", "cloud_received")
DEFAULT_TIME_BASIS = "edge_received"
CURSOR_VERSION = 1
MAX_SEQ = 2**63 - 1  # `seq` is a BIGINT
# The alphabet ingest accepts for ids, so a cursor can only carry a stream or event id that could have been stored.
ID_PATTERN = r"^[A-Za-z0-9_.-]{1,64}$"
_ID_RE = re.compile(ID_PATTERN)


def iso(moment: datetime) -> str:
    """The one timestamp format of responses and cursors, so a cursor carries a time back exactly."""
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _iso_or_none(moment: datetime | None) -> str | None:
    return None if moment is None else iso(moment)


# --- authorisation -------------------------------------------------------------------------------------------


def tenant_for_token(control: ConnectionPool, token: str, now: datetime) -> str | None:
    """The tenant a live token belongs to: neither revoked nor past `expires_at`. Nothing is cached, so a revoked
    token is refused at once."""
    with control.connection() as conn:
        row = conn.execute(
            "SELECT tenant_id FROM query_token WHERE token_hash = %s AND revoked_at IS NULL AND expires_at > %s",
            (hash_token(token), now),
        ).fetchone()
    return None if row is None else row[0]


def authorize(control: ConnectionPool, tenant_id: str, device_id: str, deployment_id: str) -> None:
    with control.connection() as conn:
        if conn.execute(
            "SELECT 1 FROM deployment WHERE deployment_id = %s AND tenant_id = %s", (deployment_id, tenant_id)
        ).fetchone() is None:
            raise Rejection(404, "deployment_not_found", f"no deployment {deployment_id!r}")
        if conn.execute("SELECT 1 FROM device WHERE device_id = %s AND tenant_id = %s", (device_id, tenant_id)).fetchone() is None:
            raise Rejection(404, "device_not_found", f"no device {device_id!r}")


# --- parameters ----------------------------------------------------------------------------------------------


def parse_instant(name: str, text: str) -> datetime:
    try:
        moment = datetime.fromisoformat(text)
        if moment.tzinfo is None:
            raise Rejection(422, "invalid_parameter", f"{name} needs a UTC offset or Z")
        return moment.astimezone(UTC)
    except ValueError as error:
        raise Rejection(422, "invalid_parameter", f"{name} is not an ISO 8601 time") from error
    except OverflowError as error:  # year 1 with an offset, or year 9999
        raise Rejection(422, "invalid_parameter", f"{name} is out of range") from error


@dataclass(frozen=True)
class Window:
    """Half-open `[start, end)` on `timeline_at`."""

    start: datetime
    end: datetime

    def __post_init__(self) -> None:
        if not timedelta(0) < self.end - self.start <= MAX_WINDOW:
            raise Rejection(422, "invalid_window", f"from must be before to, at most {MAX_WINDOW.days} days apart")

    @classmethod
    def resolve(cls, start_text: str | None, end_text: str | None, clock: Clock) -> Window:
        end = parse_instant("to", end_text) if end_text is not None else clock().astimezone(UTC)
        try:
            start = parse_instant("from", start_text) if start_text is not None else end - DEFAULT_WINDOW
        except OverflowError as error:
            raise Rejection(422, "invalid_parameter", "to is too early for the default 24 hour window") from error
        return cls(start, end)


def _encode_cursor(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _decode_cursor(text: str) -> dict[str, Any]:
    try:
        payload = json.loads(base64.urlsafe_b64decode(text + "=" * (-len(text) % 4)))
    except (ValueError, RecursionError) as error:  # bad base64, bad UTF-8, bad JSON, nesting too deep
        raise Rejection(422, "invalid_cursor", "the cursor does not decode") from error
    if not isinstance(payload, dict) or payload.get("v") != CURSOR_VERSION:
        raise Rejection(422, "invalid_cursor", "the cursor is not one this service issued")
    return payload


def _valid_key_part(part: object, kind: type) -> bool:
    """A cursor key part is bound into SQL, so it must be a value ingest could have stored: an id, or a sequence number."""
    if kind is int:
        return isinstance(part, int) and not isinstance(part, bool) and 0 <= part <= MAX_SEQ
    return isinstance(part, str) and _ID_RE.fullmatch(part) is not None


@dataclass(frozen=True)
class _Page:
    """A decoded cursor: the window and basis it pinned, and the last key already delivered."""

    window: Window
    time_basis: str | None
    key: tuple[Any, ...]


def _open_cursor(
    text: str, *, device_id: str, deployment_id: str, start_text: str | None, end_text: str | None,
    time_basis: str | None, shape: tuple[type, ...], has_basis: bool,
) -> _Page:
    """Check a cursor against this request. The cursor fixes device, deployment, basis and window; a request that
    names any of them differently is refused rather than silently answered for another scope."""
    payload = _decode_cursor(text)
    try:
        key = payload["k"]
        pinned_basis = payload["b"] if has_basis else None
        if (
            not isinstance(key, list) or len(key) != len(shape) + 1 or not isinstance(key[0], str)
            or any(not _valid_key_part(part, kind) for part, kind in zip(key[1:], shape, strict=True))
            or (has_basis and pinned_basis not in TIME_BASES) or ("b" in payload) != has_basis
        ):
            raise ValueError("malformed key")
        page = _Page(
            Window(parse_instant("f", payload["f"]), parse_instant("u", payload["u"])),
            pinned_basis,
            (parse_instant("k", key[0]), *key[1:]),
        )
        pinned_device, pinned_deployment = payload["d"], payload["p"]
    except (KeyError, TypeError, ValueError, OverflowError, Rejection) as error:
        raise Rejection(422, "invalid_cursor", "the cursor is not one this service issued") from error
    if (pinned_device, pinned_deployment) != (device_id, deployment_id):
        raise Rejection(422, "cursor_mismatch", "the cursor belongs to another device or deployment")
    named = (
        (start_text, page.window.start, "from"),
        (end_text, page.window.end, "to"),
    )
    for text_value, pinned, name in named:
        if text_value is not None and parse_instant(name, text_value) != pinned:
            raise Rejection(422, "cursor_mismatch", f"{name} differs from the cursor's window")
    if time_basis is not None and time_basis != page.time_basis:
        raise Rejection(422, "cursor_mismatch", "time_basis differs from the cursor's")
    return page


# --- telemetry statements ------------------------------------------------------------------------------------


@contextmanager
def _bounded(pool: ConnectionPool, *, snapshot: bool = False) -> Iterator[psycopg.Connection]:
    """A connection whose every statement in this transaction is cut off after STATEMENT_TIMEOUT_MS.

    With `snapshot`, all its statements see one snapshot, so a commit between two of them cannot make the second
    disagree with the first (the timeline counts rows to choose a resolution, then fetches them)."""
    with pool.connection() as conn, conn.transaction():
        conn.execute(f"SET LOCAL statement_timeout = {STATEMENT_TIMEOUT_MS}")
        if snapshot:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        yield conn


def metric_catalog(telemetry: ConnectionPool) -> list[dict[str, Any]]:
    with _bounded(telemetry) as conn:
        return _catalog(conn)


def _catalog(conn: psycopg.Connection) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT metric_id, name, unit, valid_min, valid_max FROM metric_catalog ORDER BY metric_id").fetchall()
    return [
        {"metric_id": metric_id, "name": name, "unit": unit, "valid_min": valid_min, "valid_max": valid_max}
        for metric_id, name, unit, valid_min, valid_max in rows
    ]


def _requested(catalog: list[dict[str, Any]], text: str | None) -> list[dict[str, Any]]:
    if text is None:
        return catalog
    by_id = {entry["metric_id"]: entry for entry in catalog}
    chosen: dict[str, dict[str, Any]] = {}
    for metric_id in text.split(","):
        if metric_id not in by_id:
            raise Rejection(422, "unknown_metric", f"no metric {metric_id!r}; the catalog has {', '.join(by_id)}")
        chosen[metric_id] = by_id[metric_id]
    return list(chosen.values())


def _bucket_width(window: Window, per_series: int) -> int:
    seconds = (window.end - window.start).total_seconds()
    return next((width for width in BUCKET_WIDTHS_S if -(-seconds // width) + 1 <= per_series), BUCKET_WIDTHS_S[-1])


_SCOPE = (
    "device_id = %(device)s AND deployment_id = %(deployment)s AND time_basis = %(basis)s"
    " AND timeline_at >= %(start)s AND timeline_at < %(end)s"
)


def timeline(
    telemetry: ConnectionPool, *, device_id: str, deployment_id: str, time_basis: str, window: Window,
    metrics_text: str | None, max_points: int,
) -> dict[str, Any]:
    """Raw points when every requested series fits the point budget, else the finest bucket width that does."""
    with _bounded(telemetry, snapshot=True) as conn:
        chosen = _requested(_catalog(conn), metrics_text)
        ids = [entry["metric_id"] for entry in chosen]
        per_series = min(max_points, MAX_POINTS_PER_REQUEST // len(ids))
        scope = {
            "device": device_id, "deployment": deployment_id, "basis": time_basis,
            "start": window.start, "end": window.end, "metrics": ids,
        }
        counts = conn.execute(
            f"SELECT max(n) FROM (SELECT count(*) AS n FROM telemetry_point WHERE {_SCOPE}"
            " AND metric_id = ANY(%(metrics)s) GROUP BY metric_id) AS per_metric",
            scope,
        ).fetchone()
        series: dict[str, list[dict[str, Any]]] = {metric_id: [] for metric_id in ids}
        width: int | None = None
        if counts[0] is None or counts[0] <= per_series:
            for metric_id, at, value, quality, error_code, stream_id, seq in conn.execute(
                "SELECT metric_id, timeline_at, value, quality, error_code, stream_id, seq FROM telemetry_point"
                f" WHERE {_SCOPE} AND metric_id = ANY(%(metrics)s) ORDER BY metric_id, timeline_at, stream_id, seq",
                scope,
            ):
                series[metric_id].append(
                    {"t": iso(at), "value": value, "quality": quality, "error_code": error_code, "stream_id": stream_id, "seq": seq}
                )
        else:
            width = _bucket_width(window, per_series)
            for metric_id, bucket, low, high, total, valid, samples in conn.execute(
                "SELECT metric_id, time_bucket(make_interval(secs => %(width)s::double precision), timeline_at) AS bucket,"
                "       min(value) FILTER (WHERE quality = 'valid'), max(value) FILTER (WHERE quality = 'valid'),"
                "       sum(value) FILTER (WHERE quality = 'valid'), count(*) FILTER (WHERE quality = 'valid'), count(*)"
                f" FROM telemetry_point WHERE {_SCOPE} AND metric_id = ANY(%(metrics)s)"
                " GROUP BY metric_id, bucket ORDER BY metric_id, bucket",
                {**scope, "width": width},
            ):
                series[metric_id].append(
                    {
                        "t": iso(bucket),
                        "avg": None if valid == 0 else total / valid,
                        "min": low,
                        "max": high,
                        "valid_count": valid,
                        "sample_count": samples,
                    }
                )
    return {
        "device_id": device_id,
        "deployment_id": deployment_id,
        "time_basis": time_basis,
        "from": iso(window.start),
        "to": iso(window.end),
        "resolution": "raw" if width is None else "bucket",
        "bucket_width_s": width,
        "series": [
            {"metric_id": entry["metric_id"], "name": entry["name"], "unit": entry["unit"], "points": series[entry["metric_id"]]}
            for entry in chosen
        ],
    }


def samples(
    telemetry: ConnectionPool, *, device_id: str, deployment_id: str, time_basis: str | None, start_text: str | None,
    end_text: str | None, limit: int, cursor: str | None, clock: Clock,
) -> dict[str, Any]:
    """One page of samples, newest first, each with all of its metrics (keyset paging, cloud-design.md section 5)."""
    if cursor is None:
        window, basis, after = Window.resolve(start_text, end_text, clock), time_basis or DEFAULT_TIME_BASIS, None
    else:
        page = _open_cursor(
            cursor, device_id=device_id, deployment_id=deployment_id, start_text=start_text, end_text=end_text,
            time_basis=time_basis, shape=(str, int), has_basis=True,
        )
        window, basis, after = page.window, page.time_basis, page.key
    scope = {
        "device": device_id, "deployment": deployment_id, "basis": basis, "start": window.start, "end": window.end,
        "limit": limit + 1,
        **({} if after is None else {"after_at": after[0], "after_stream": after[1], "after_seq": after[2]}),
    }
    with _bounded(telemetry, snapshot=True) as conn:
        keys = conn.execute(
            f"SELECT DISTINCT timeline_at, stream_id, seq FROM telemetry_point WHERE {_SCOPE}"
            + (" AND (timeline_at, stream_id, seq) < (%(after_at)s, %(after_stream)s, %(after_seq)s)" if after else "")
            + " ORDER BY timeline_at DESC, stream_id DESC, seq DESC LIMIT %(limit)s",
            scope,
        ).fetchall()
        page_keys, more = keys[:limit], len(keys) > limit
        found: dict[tuple[datetime, str, int], dict[str, Any]] = {}
        if page_keys:
            # The page's own span bounds the chunks the second statement reads.
            rows = conn.execute(
                "SELECT p.timeline_at, p.stream_id, p.seq, p.metric_id, p.value, p.quality, p.error_code, p.uptime_ms,"
                "       p.edge_received_at, p.received_at, c.firmware_version, c.sensor_revision, c.config_version"
                "  FROM telemetry_point p JOIN sample_context c USING (context_id)"
                " WHERE p.device_id = %(device)s AND p.deployment_id = %(deployment)s AND p.time_basis = %(basis)s"
                "   AND p.timeline_at >= %(first)s AND p.timeline_at <= %(last)s"
                "   AND (p.timeline_at, p.stream_id, p.seq) IN"
                "       (SELECT * FROM unnest(%(at)s::timestamptz[], %(stream)s::text[], %(seq)s::bigint[]))"
                " ORDER BY p.timeline_at DESC, p.stream_id DESC, p.seq DESC, p.metric_id",
                {
                    **scope,
                    "first": page_keys[-1][0],
                    "last": page_keys[0][0],
                    "at": [key[0] for key in page_keys],
                    "stream": [key[1] for key in page_keys],
                    "seq": [key[2] for key in page_keys],
                },
            )
            for (at, stream_id, seq, metric_id, value, quality, error_code, uptime_ms, edge_at, received_at,
                 firmware, revision, config) in rows:
                sample = found.setdefault(
                    (at, stream_id, seq),
                    {
                        "timeline_at": iso(at), "stream_id": stream_id, "seq": seq, "uptime_ms": uptime_ms,
                        "edge_received_at": _iso_or_none(edge_at), "received_at": iso(received_at),
                        "firmware_version": firmware, "sensor_revision": revision, "config_version": config,
                        "metrics": {},
                    },
                )
                sample["metrics"][metric_id] = {"value": value, "quality": quality, "error_code": error_code}
    next_cursor = None
    if more:
        at, stream_id, seq = page_keys[-1]
        next_cursor = _encode_cursor(
            {
                "v": CURSOR_VERSION, "d": device_id, "p": deployment_id, "b": basis, "f": iso(window.start),
                "u": iso(window.end), "k": [iso(at), stream_id, seq],
            }
        )
    # A sample whose chunk retention dropped between the two statements is gone, not an error.
    return {"samples": [found[key] for key in page_keys if key in found], "next_cursor": next_cursor}


def events(
    telemetry: ConnectionPool, *, device_id: str, deployment_id: str, start_text: str | None, end_text: str | None,
    limit: int, cursor: str | None, clock: Clock,
) -> dict[str, Any]:
    """One page of device events, newest first."""
    if cursor is None:
        window, after = Window.resolve(start_text, end_text, clock), None
    else:
        page = _open_cursor(
            cursor, device_id=device_id, deployment_id=deployment_id, start_text=start_text, end_text=end_text,
            time_basis=None, shape=(str,), has_basis=False,
        )
        window, after = page.window, page.key
    with _bounded(telemetry) as conn:
        rows = conn.execute(
            "SELECT event_id, event_type, stream_id, time_basis, timeline_at, observed_at, time_quality, detail, received_at"
            " FROM device_event WHERE device_id = %(device)s AND deployment_id = %(deployment)s"
            "   AND timeline_at >= %(start)s AND timeline_at < %(end)s"
            + (" AND (timeline_at, event_id) < (%(after_at)s, %(after_event)s)" if after else "")
            + " ORDER BY timeline_at DESC, event_id DESC LIMIT %(limit)s",
            {
                "device": device_id, "deployment": deployment_id, "start": window.start, "end": window.end,
                "limit": limit + 1,
                **({} if after is None else {"after_at": after[0], "after_event": after[1]}),
            },
        ).fetchall()
    page_rows = rows[:limit]
    next_cursor = None
    if len(rows) > limit:
        next_cursor = _encode_cursor(
            {
                "v": CURSOR_VERSION, "d": device_id, "p": deployment_id, "f": iso(window.start), "u": iso(window.end),
                "k": [iso(page_rows[-1][4]), page_rows[-1][0]],
            }
        )
    return {
        "events": [
            {
                "event_id": event_id, "event_type": event_type, "stream_id": stream_id, "time_basis": basis,
                "timeline_at": iso(at), "observed_at": _iso_or_none(observed_at), "time_quality": quality,
                "detail": detail, "received_at": iso(received_at),
            }
            for event_id, event_type, stream_id, basis, at, observed_at, quality, detail, received_at in page_rows
        ],
        "next_cursor": next_cursor,
    }


# --- overview ------------------------------------------------------------------------------------------------


def _fresh(moment: datetime, now: datetime, heartbeat_period_s: float) -> bool:
    return now - moment <= timedelta(seconds=STALE_AFTER_PERIODS * heartbeat_period_s)


def overview(telemetry: ConnectionPool, control: ConnectionPool, tenant_id: str, now: datetime) -> dict[str, Any]:
    """The tenant's deployments with their assigned UNOs and latest readings, and its Pis with their presence."""
    with control.connection() as conn:
        deployments = conn.execute(
            "SELECT deployment_id, name FROM deployment WHERE tenant_id = %s ORDER BY deployment_id", (tenant_id,)
        ).fetchall()
        assigned = conn.execute(
            "SELECT a.deployment_id, a.device_id, a.reporter_id FROM assignment a JOIN deployment d USING (deployment_id)"
            " WHERE d.tenant_id = %(tenant)s AND a.valid_from <= %(now)s AND (a.valid_to IS NULL OR a.valid_to > %(now)s)"
            " ORDER BY a.deployment_id, a.device_id",
            {"tenant": tenant_id, "now": now},
        ).fetchall()
        reporter_rows = conn.execute(
            "SELECT r.reporter_id, r.status, p.last_seen_at, p.pending_batches, p.oldest_pending_at,"
            "       p.applied_config_version, p.desired_config_version, p.certificate_not_after, p.heartbeat_period_s,"
            "       p.devices"
            "  FROM reporter r LEFT JOIN device_presence p USING (reporter_id) WHERE r.tenant_id = %s"
            " ORDER BY r.reporter_id",
            (tenant_id,),
        ).fetchall()
    latest: dict[tuple[str, str], list[dict[str, Any]]] = {}
    if assigned:
        with _bounded(telemetry) as conn:
            for device_id, deployment_id, metric_id, value, at in conn.execute(
                "SELECT device_id, deployment_id, metric_id, value, timeline_at FROM latest_metric"
                " WHERE (device_id, deployment_id) IN (SELECT * FROM unnest(%s::text[], %s::text[]))"
                " ORDER BY device_id, deployment_id, metric_id",
                ([row[1] for row in assigned], [row[0] for row in assigned]),
            ):
                latest.setdefault((device_id, deployment_id), []).append(
                    {"metric_id": metric_id, "value": value, "timeline_at": iso(at)}
                )
    presence = {row[0]: row for row in reporter_rows}
    devices_by_deployment: dict[str, list[dict[str, Any]]] = {}
    for deployment_id, device_id, reporter_id in assigned:
        *_, period, entries = presence[reporter_id]
        report = next(
            (e for e in entries or [] if e.get("device_id") == device_id and e.get("deployment_id") == deployment_id), None
        )
        observed = None if report is None else report.get("observed_at")
        seen_recently = observed is not None and _fresh(datetime.fromisoformat(observed), now, period)
        devices_by_deployment.setdefault(deployment_id, []).append(
            {
                "device_id": device_id,
                "reporter_id": reporter_id,
                "link_state": report["link_state"] if seen_recently else "unknown",
                "observed_at": observed,
                "last_received_at": None if report is None else report.get("last_received_at"),
                "latest": latest.get((device_id, deployment_id), []),
            }
        )
    return {
        "deployments": [
            {"deployment_id": deployment_id, "name": name, "devices": devices_by_deployment.get(deployment_id, [])}
            for deployment_id, name in deployments
        ],
        "reporters": [
            {
                "reporter_id": reporter_id,
                "status": status,
                "presence": "unknown" if last_seen_at is None else "online" if _fresh(last_seen_at, now, period) else "stale",
                "last_seen_at": _iso_or_none(last_seen_at),
                "pending_batches": pending,
                "oldest_pending_at": _iso_or_none(oldest_pending_at),
                "applied_config_version": applied,
                "desired_config_version": desired,
                "certificate_not_after": _iso_or_none(not_after),
            }
            for reporter_id, status, last_seen_at, pending, oldest_pending_at, applied, desired, not_after, period, _ in reporter_rows
        ],
    }
