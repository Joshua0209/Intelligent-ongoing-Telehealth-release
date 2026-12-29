"""Decode and validate one `envhealth.batch.v1` request body. No I/O.

Everything here decides between "reject the whole batch, write nothing" and a
`ParsedBatch` the store can write. The digest is the SHA-256 of the
decompressed bytes exactly as the Pi froze them, so it never depends on how
the body was compressed or re-serialised.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import zlib
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

SCHEMA = "envhealth.batch.v1"

MAX_COMPRESSED_BYTES = 1 << 20
MAX_DECOMPRESSED_BYTES = 4 << 20
MAX_RECORDS = 1000
RETRY_WINDOW = timedelta(days=7)

QUALITIES = ("valid", "invalid", "missing")
TIME_QUALITIES = ("synced", "unsynced")
TIME_BASES = ("edge_received", "cloud_received")

_ID_RE = re.compile(r"[A-Za-z0-9_.-]{1,64}")  # fullmatch only: `$` would also accept a trailing newline
_UTC_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,6})?Z$")
MAX_TEXT = 128
_MAX_INT = 2**63 - 1


class Rejection(Exception):
    """The whole batch is refused and nothing is written."""

    def __init__(self, status: int, reason: str, detail: str = "") -> None:
        super().__init__(f"{status} {reason}: {detail}")
        self.status = status
        self.reason = reason
        self.detail = detail


@dataclass(frozen=True)
class Metric:
    metric_id: str
    value: float | None
    quality: str
    error_code: str | None


@dataclass(frozen=True)
class Sample:
    stream_id: str
    seq: int
    uptime_ms: int
    edge_received_at: datetime | None
    firmware_version: str
    sensor_revision: str
    config_version: str
    metrics: tuple[Metric, ...]


@dataclass(frozen=True)
class Event:
    event_id: str
    event_type: str
    stream_id: str | None
    observed_at: datetime | None
    time_quality: str
    detail: str  # canonical JSON text, compared as text


@dataclass(frozen=True)
class ParsedBatch:
    device_id: str
    deployment_id: str
    batch_id: str
    batch_created_at: datetime
    digest: str
    raw: bytes
    samples: tuple[Sample, ...]
    events: tuple[Event, ...]

    @property
    def record_count(self) -> int:
        return len(self.samples) + len(self.events)


def decompress(body: bytes, content_encoding: str | None) -> bytes:
    """Bounded decompression: a small gzip body must not expand without limit."""
    if len(body) > MAX_COMPRESSED_BYTES:
        raise Rejection(413, "payload_too_large", f"body exceeds {MAX_COMPRESSED_BYTES} bytes")
    encoding = (content_encoding or "identity").strip().lower()
    if encoding == "identity":
        if len(body) > MAX_DECOMPRESSED_BYTES:
            raise Rejection(413, "payload_too_large", f"body exceeds {MAX_DECOMPRESSED_BYTES} bytes")
        return body
    if encoding != "gzip":
        raise Rejection(422, "unsupported_encoding", encoding)
    inflater = zlib.decompressobj(wbits=31)
    try:
        out = inflater.decompress(body, MAX_DECOMPRESSED_BYTES + 1)
        if inflater.unconsumed_tail or len(out) > MAX_DECOMPRESSED_BYTES:
            raise Rejection(413, "payload_too_large", f"decompressed body exceeds {MAX_DECOMPRESSED_BYTES} bytes")
        if not inflater.eof:
            raise zlib.error("truncated gzip stream")
        if inflater.unused_data:
            raise zlib.error("data after the gzip stream")
    except zlib.error as error:
        raise Rejection(422, "invalid_encoding", str(error)) from error
    return out


def parse_batch(body: bytes, content_encoding: str | None, now: datetime) -> ParsedBatch:
    raw = decompress(body, content_encoding)
    try:
        document = json.loads(raw.decode("utf-8"), parse_constant=_reject_constant)
    except (UnicodeDecodeError, ValueError, RecursionError) as error:
        raise Rejection(422, "invalid_json", str(error)) from error

    root = field_object(document, "batch")
    if root.get("schema") != SCHEMA:
        raise schema_violation(f"schema must be {SCHEMA!r}")
    device_id = field_identifier(root, "device_id")
    deployment_id = field_identifier(root, "deployment_id")
    batch_id = field_identifier(root, "batch_id")
    created = field_timestamp(root.get("batch_created_at"), "batch_created_at")
    if created is None:
        raise schema_violation("batch_created_at is required")
    records = root.get("records")
    if not isinstance(records, list) or not records:
        raise schema_violation("records must be a non-empty array")
    if len(records) > MAX_RECORDS:
        raise Rejection(413, "too_many_records", f"{len(records)} records, limit {MAX_RECORDS}")
    if now - created > RETRY_WINDOW:
        raise Rejection(422, "retry_window_expired", f"batch_created_at {root['batch_created_at']}")

    samples: list[Sample] = []
    events: list[Event] = []
    sample_keys: set[tuple[str, int]] = set()
    event_ids: set[str] = set()
    for index, entry in enumerate(records):
        record = field_object(entry, f"records[{index}]")
        kind = record.get("kind")
        if kind == "sample":
            sample = _sample(record, f"records[{index}]")
            key = (sample.stream_id, sample.seq)
            if key in sample_keys:
                raise Rejection(422, "duplicate_record", f"sample {key} appears twice")
            sample_keys.add(key)
            samples.append(sample)
        elif kind == "event":
            event = _event(record, f"records[{index}]")
            if event.event_id in event_ids:
                raise Rejection(422, "duplicate_record", f"event {event.event_id!r} appears twice")
            event_ids.add(event.event_id)
            events.append(event)
        else:
            raise schema_violation(f"records[{index}].kind must be 'sample' or 'event'")

    return ParsedBatch(
        device_id=device_id,
        deployment_id=deployment_id,
        batch_id=batch_id,
        batch_created_at=created,
        digest=hashlib.sha256(raw).hexdigest(),
        raw=raw,
        samples=tuple(samples),
        events=tuple(events),
    )


def _sample(record: dict[str, Any], where: str) -> Sample:
    metrics_in = field_object(record.get("metrics"), f"{where}.metrics")
    if not metrics_in:
        raise schema_violation(f"{where}.metrics must not be empty")
    metrics = tuple(_metric(name, entry, f"{where}.metrics.{name}") for name, entry in metrics_in.items())
    return Sample(
        stream_id=field_identifier(record, "stream_id", where),
        seq=field_integer(record.get("seq"), f"{where}.seq"),
        uptime_ms=field_integer(record.get("uptime_ms"), f"{where}.uptime_ms"),
        edge_received_at=field_timestamp(record.get("edge_received_at"), f"{where}.edge_received_at"),
        firmware_version=field_text(record.get("firmware_version"), f"{where}.firmware_version"),
        sensor_revision=field_text(record.get("sensor_revision"), f"{where}.sensor_revision"),
        config_version=field_text(record.get("config_version"), f"{where}.config_version"),
        metrics=metrics,
    )


def _metric(name: str, entry: object, where: str) -> Metric:
    if not _ID_RE.fullmatch(name):
        raise schema_violation(f"{where}: invalid metric id")
    fields = field_object(entry, where)
    quality = fields.get("quality")
    if quality not in QUALITIES:
        raise schema_violation(f"{where}.quality must be one of {QUALITIES}")
    value = fields.get("value")
    if value is not None:
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise schema_violation(f"{where}.value must be a finite number or null")
        try:
            value = float(value)  # an int beyond float range is not a reading
        except OverflowError:
            value = math.inf
        if not math.isfinite(value):
            raise schema_violation(f"{where}.value must be a finite number or null")
    if quality == "valid" and value is None:
        raise schema_violation(f"{where}: a valid reading needs a value")
    if quality == "missing" and value is not None:
        raise schema_violation(f"{where}: a missing reading must have a null value")
    error_code = fields.get("error_code")
    if error_code is not None:
        error_code = field_text(error_code, f"{where}.error_code")
    return Metric(name, value, quality, error_code)


def _event(record: dict[str, Any], where: str) -> Event:
    observed_at = field_timestamp(record.get("observed_at"), f"{where}.observed_at")
    time_quality = record.get("time_quality")
    if time_quality not in TIME_QUALITIES:
        raise schema_violation(f"{where}.time_quality must be one of {TIME_QUALITIES}")
    if time_quality == "synced" and observed_at is None:
        raise schema_violation(f"{where}: a synced event needs observed_at")
    stream_id = record.get("stream_id")
    if stream_id is not None:
        stream_id = field_identifier(record, "stream_id", where)
    detail = record.get("detail", {})
    field_object(detail, f"{where}.detail")
    _require_storable_tree(detail, f"{where}.detail")
    detail_text = json.dumps(detail, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return Event(
        event_id=field_identifier(record, "event_id", where),
        event_type=field_text(record.get("event_type"), f"{where}.event_type"),
        stream_id=stream_id,
        observed_at=observed_at,
        time_quality=time_quality,
        detail=detail_text,
    )


def schema_violation(detail: str) -> Rejection:
    return Rejection(422, "schema_violation", detail)


def _reject_constant(name: str) -> Any:
    raise ValueError(f"{name} is not valid JSON")


def field_object(value: object, where: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise schema_violation(f"{where} must be an object")
    return value


def field_identifier(parent: dict[str, Any], key: str, where: str = "batch") -> str:
    value = parent.get(key)
    if not isinstance(value, str) or not _ID_RE.fullmatch(value):
        raise schema_violation(f"{where}.{key} must match {_ID_RE.pattern}")
    return value


def field_text(value: object, where: str) -> str:
    if not isinstance(value, str) or not value or len(value) > MAX_TEXT:
        raise schema_violation(f"{where} must be a non-empty string of at most {MAX_TEXT} characters")
    _require_storable(value, where)
    return value


def _require_storable(text: str, where: str) -> None:
    """PostgreSQL text holds neither NUL nor a lone surrogate, which JSON escapes can produce."""
    if "\x00" in text:
        raise schema_violation(f"{where} must not contain NUL")
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        raise schema_violation(f"{where} must not contain an unpaired surrogate") from None


def _require_storable_tree(value: object, where: str) -> None:
    """Every key and string inside a JSON value is storable and every number is finite.

    Iterative: the parser accepts nesting that is deeper than a recursive walk could follow."""
    pending = [value]
    while pending:
        node = pending.pop()
        if isinstance(node, dict):
            for key, child in node.items():
                _require_storable(key, where)
                pending.append(child)
        elif isinstance(node, list):
            pending.extend(node)
        elif isinstance(node, str):
            _require_storable(node, where)
        elif isinstance(node, float) and not math.isfinite(node):
            raise schema_violation(f"{where} must contain only finite numbers")


def field_integer(value: object, where: str, maximum: int = _MAX_INT) -> int:
    """A non-negative integer no larger than `maximum`, which a caller lowers to the size of the column that stores it."""
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= maximum:
        raise schema_violation(f"{where} must be a non-negative integer" + ("" if maximum == _MAX_INT else f" of at most {maximum}"))
    return value


def field_timestamp(value: object, where: str) -> datetime | None:
    """RFC 3339 UTC with a literal Z, or None. Other offsets would hide clock mistakes."""
    if value is None:
        return None
    if not isinstance(value, str) or not _UTC_RE.match(value):
        raise schema_violation(f"{where} must be a UTC timestamp ending in Z, or null")
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)
    except ValueError as error:
        raise schema_violation(f"{where}: {error}") from error
