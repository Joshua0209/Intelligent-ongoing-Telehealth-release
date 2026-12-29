"""The shared write layer for wearable records (docs/track-a/garmin-design.md, 2.3, 2.4 and 2.7).

`adopt` decides whether a record replaces the version in use and, if it does, replaces the summary and every
sample derived from it in the caller's transaction. A plain `ON CONFLICT DO UPDATE` would not do: an offset
that the newer version no longer has must disappear, not keep its old value.

Rules, for a record with the key of one in use (Health API 5.1; a resend can arrive late):

1. same digest: a duplicate, nothing to do;
2. shorter duration: the old version arrived late, refused (an update never has a shorter duration);
3. longer duration: adopted;
4. same duration, other content: adopted if it was received later, and recorded in `wearable_conflict`
   either way, since the record carries nothing that says which one is newer;

and for sleep, which a person can edit so that it gets shorter, only reception time decides.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime

import psycopg
from psycopg.types.json import Jsonb

from telehealth_cloud.garmin_record import SOURCE, user_prefix
from telehealth_cloud.garmin_registry import Period
from telehealth_cloud.wearable_decode import Decoded, Sample, epoch_steps

INSERTED, REPLACED, DUPLICATE, STALE = "inserted", "replaced", "duplicate", "stale"

# Summaries Garmin recalculates and sends whole again, where the latest received wins and a longer duration
# means nothing: a night's sleep or an activity a person edited, breathing readings that were revised, and what
# carries only a calendar date or a single instant.
LATEST_WINS = frozenset(
    {"sleeps", "manuallyUpdatedActivities", "userMetrics", "nutrition", "hydration", "bodyComps", "bloodPressures", "breathingVariations"}
)
CONFLICT_ADOPTED, CONFLICT_KEPT = "conflict_adopted", "conflict_kept"

_SUMMARY_KEY = "source = %s AND source_user_id = %s AND summary_type = %s AND start_time = %s AND variant = %s"
_SAMPLE_COLUMNS = (
    "source, source_user_id, metric_id, sample_at, value, quality, error_code, span_s,"
    " summary_type, summary_start, summary_variant"
)


def instant(seconds: float) -> datetime:
    return datetime.fromtimestamp(seconds, UTC)


@dataclass(frozen=True)
class Received:
    """A decoded record with where it came from."""

    source_user_id: str
    decoded: Decoded
    record: dict
    digest: str
    received_at: datetime
    source: str = SOURCE


def _insert_samples(conn: psycopg.Connection, received: Received, samples: Iterable[Sample], key: tuple) -> None:
    summary_type, summary_start, variant = key
    conn.cursor().executemany(
        f"INSERT INTO wearable_sample ({_SAMPLE_COLUMNS}) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
        " ON CONFLICT (source, source_user_id, metric_id, sample_at) DO UPDATE SET"
        " value = EXCLUDED.value, quality = EXCLUDED.quality, error_code = EXCLUDED.error_code,"
        " span_s = EXCLUDED.span_s, summary_type = EXCLUDED.summary_type,"
        " summary_start = EXCLUDED.summary_start, summary_variant = EXCLUDED.summary_variant",
        [
            (
                received.source,
                received.source_user_id,
                sample.metric_id,
                instant(sample.at),
                sample.value,
                sample.quality,
                sample.error_code,
                sample.span_s,
                summary_type,
                summary_start,
                variant,
            )
            for sample in samples
        ],
    )


def _recompute_epoch_steps(conn: psycopg.Connection, received: Received) -> None:
    """The steps of the epoch are a sum over its activity-type records, so they are recomputed from all of them."""
    decoded = received.decoded
    start = instant(decoded.start)
    records = [
        row[0]
        for row in conn.execute(
            "SELECT record FROM wearable_summary"
            " WHERE source = %s AND source_user_id = %s AND summary_type = 'epochs' AND start_time = %s",
            (received.source, received.source_user_id, start),
        )
    ]
    conn.execute(
        "DELETE FROM wearable_sample WHERE source = %s AND source_user_id = %s AND metric_id = 'steps' AND sample_at = %s",
        (received.source, received.source_user_id, start),
    )
    _insert_samples(conn, received, [epoch_steps(decoded.start, records)], ("epochs", start, ""))


def _replace(conn: psycopg.Connection, received: Received) -> None:
    decoded = received.decoded
    start = instant(decoded.start)
    conn.execute(
        "INSERT INTO wearable_summary (source, source_user_id, summary_type, start_time, variant, duration_s,"
        " calendar_date, record, record_digest, received_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
        " ON CONFLICT (source, source_user_id, summary_type, start_time, variant) DO UPDATE SET"
        " duration_s = EXCLUDED.duration_s, calendar_date = EXCLUDED.calendar_date, record = EXCLUDED.record,"
        " record_digest = EXCLUDED.record_digest, received_at = EXCLUDED.received_at",
        (
            received.source,
            received.source_user_id,
            decoded.summary_type,
            start,
            decoded.variant,
            decoded.duration,
            decoded.calendar_date,
            Jsonb(received.record),
            received.digest,
            received.received_at,
        ),
    )
    conn.execute(
        "DELETE FROM wearable_sample WHERE source = %s AND source_user_id = %s"
        " AND summary_type = %s AND summary_start = %s AND summary_variant = %s",
        (received.source, received.source_user_id, decoded.summary_type, start, decoded.variant),
    )
    _insert_samples(conn, received, decoded.samples, (decoded.summary_type, start, decoded.variant))
    if decoded.summary_type == "epochs":
        _recompute_epoch_steps(conn, received)


def adopt(conn: psycopg.Connection, received: Received) -> str:
    """Apply one record in the caller's transaction and say what happened (INSERTED, REPLACED, DUPLICATE, STALE,
    CONFLICT_ADOPTED or CONFLICT_KEPT). Concurrent writers of one key are serialised by the row lock."""
    decoded = received.decoded
    key = (received.source, received.source_user_id, decoded.summary_type, instant(decoded.start), decoded.variant)
    row = conn.execute(
        f"SELECT duration_s, record_digest, received_at FROM wearable_summary WHERE {_SUMMARY_KEY} FOR UPDATE", key
    ).fetchone()
    if row is None:
        _replace(conn, received)
        return INSERTED
    old_duration, old_digest, old_received_at = row
    if old_digest == received.digest:
        # The same content seen again is the newest sighting of it: a later comparison with another version
        # of equal duration must not decide by an older receipt, whatever order the objects are read in.
        conn.execute(
            f"UPDATE wearable_summary SET received_at = %s WHERE {_SUMMARY_KEY} AND received_at < %s",
            (received.received_at, *key, received.received_at),
        )
        return DUPLICATE
    newer = received.received_at >= old_received_at
    if decoded.summary_type in LATEST_WINS:
        if not newer:
            return STALE
        _replace(conn, received)
        return REPLACED
    if decoded.duration < old_duration:
        return STALE
    if decoded.duration > old_duration:
        _replace(conn, received)
        return REPLACED
    # A pair of versions is one conflict however often, and in whichever order, the objects are read again.
    first_time = conn.execute(
        "INSERT INTO wearable_conflict (source, source_user_id, summary_type, start_time, variant,"
        " old_digest, old_received_at, new_digest, new_received_at, adopted)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
        (*key, old_digest, old_received_at, received.digest, received.received_at, "new" if newer else "old"),
    ).rowcount
    if newer:
        _replace(conn, received)
    if not first_time:
        return REPLACED if newer else DUPLICATE
    return CONFLICT_ADOPTED if newer else CONFLICT_KEPT


def sync_links(conn: psycopg.Connection, periods: Iterable[Period]) -> int:
    """Make `wearable_link` equal to the registry's periods. Returns how many rows it now holds."""
    rows = [
        (
            period.source,
            period.source_user_id,
            period.participant_id,
            period.deployment_id,
            instant(period.valid_from),
            None if period.valid_to is None else instant(period.valid_to),
        )
        for period in periods
    ]
    conn.execute("DELETE FROM wearable_link")
    conn.cursor().executemany(
        "INSERT INTO wearable_link (source, source_user_id, participant_id, deployment_id, valid_from, valid_to)"
        " VALUES (%s, %s, %s, %s, %s, %s)",
        rows,
    )
    return len(rows)


def delete_users(conn: psycopg.Connection, source: str, users: Iterable[str]) -> int:
    """Remove everything the database holds for these Garmin users: a participant's withdrawal."""
    deleted = 0
    for user in users:
        prefix = user_prefix(user)
        for table in ("wearable_sample", "wearable_summary", "wearable_conflict", "wearable_link", "risk_distribution"):
            deleted += conn.execute(f"DELETE FROM {table} WHERE source = %s AND source_user_id = %s", (source, user)).rowcount
        conn.execute("DELETE FROM wearable_loaded_object WHERE starts_with(object_key, %s)", (prefix,))
    return deleted
