"""Garmin Health API push records: what the receiver, the OAuth callback and the loader agree on.

docs/track-a/garmin-design.md, 2.2 and 2.7. A push body is a JSON object whose keys are summary types
(`dailies`, `epochs`, ...) or notification types (`deregistrations`, `userPermissionsChange`) and whose
values are lists of records. A record belongs to the Garmin `userId` it names and was measured over
`[startTimeInSeconds, startTimeInSeconds + durationInSeconds)`.

Standard library only: deploy/garmin zips this module into the Lambda functions.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any

# `wearable_link.source` of a Health API link. Other sources (Personal API, Labfront) never share IDs with it.
SOURCE = "garmin_health"

DEREGISTRATIONS = "deregistrations"
PERMISSIONS_CHANGE = "userPermissionsChange"
NOTIFICATION_TYPES = frozenset({DEREGISTRATIONS, PERMISSIONS_CHANGE})
HEALTH_EXPORT = "HEALTH_EXPORT"

# Every summary type of the Health API push (Health API 4.1) and of the Activity API push (Activity API 4.1)
# except activity files: the privacy policy names them all, and a participant's device and account produce
# the ones they can. An activity file is only a callback URL that works once, for 24 hours (Activity API 6.4);
# the details summary already carries the GPS track and every sensor reading. Any other type Garmin pushes
# is acknowledged and dropped: the project does not collect it.
COLLECTED_TYPES = frozenset(
    {
        "activities",
        "activityDetails",
        "manuallyUpdatedActivities",
        "moveIQActivities",
        "dailies",
        "epochs",
        "sleeps",
        "bodyComps",
        "stressDetails",
        "userMetrics",
        "pulseox",
        "allDayRespiration",
        "healthSnapshot",
        "hrv",
        "bloodPressures",
        "skinTemp",
        "nutrition",
        "hydration",
        "breathingVariations",
    }
)

# The type decides which time a record is measured at, so that the receiver (`window`) and the loader
# (wearable_decode) read the same field of the same record. Any other type has `startTimeInSeconds`.
INSTANT_TYPES = frozenset({"bodyComps", "bloodPressures"})  # measurementTimeInSeconds
DATE_TYPES = frozenset({"userMetrics", "nutrition", "hydration"})  # calendarDate only
READINGS_TYPES = frozenset({"breathingVariations"})  # the start and end of each entry of `readings`

# `wearable_summary.duration_s` is a signed 32-bit integer.
MAX_DURATION_S = 2_147_483_647

# A calendar date is local to the device, whose UTC offset lies between -12:00 and +14:00, so the day lies
# inside this many seconds before and after its UTC midnight.
_DAY_S = 86_400
_BEFORE_UTC_MIDNIGHT_S = 14 * 3600
_AFTER_NEXT_UTC_MIDNIGHT_S = 12 * 3600

# Raw objects: raw/garmin/user=<userId>/<summary_type>/<received>-<uuid>.json (one prefix per user, so a
# withdrawal deletes it whole).
RAW_PREFIX = "raw/garmin/"

# Garmin times are UTC seconds; anything outside 1970 to 2100 is a corrupt record, not a measurement. The bound
# also keeps a huge number from raising OverflowError in the float and datetime conversions downstream.
MAX_SECONDS = 4_102_444_800

# Garmin user IDs are hex strings or UUIDs; anything else must not become part of an S3 key.
_USER_ID = re.compile(r"[A-Za-z0-9-]{1,64}")
_SUMMARY_TYPE = re.compile(r"[A-Za-z][A-Za-z0-9]{0,39}")


class RecordError(ValueError):
    """The body or a record lacks what attribution needs: no record of it can be kept."""


@dataclass(frozen=True)
class Window:
    """Measurement interval in UTC seconds, end exclusive. `end == start` is an instant (spot checks)."""

    start: float
    end: float

    def overlaps(self, valid_from: float, valid_to: float | None) -> bool:
        """Whether any measurement in this window falls in `[valid_from, valid_to)`. An empty period, such as
        a registration undone in the same second, authorizes nothing."""
        upper = math.inf if valid_to is None else valid_to
        if upper <= valid_from:
            return False
        if self.end == self.start:
            return valid_from <= self.start < upper
        return self.start < upper and self.end > valid_from


def _number(record: dict[str, Any], field: str) -> float | None:
    value = record.get(field)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float) or not 0 <= value <= MAX_SECONDS:
        raise RecordError(f"{field} is not a time or length in seconds")
    return float(value)


def user_id(record: Any) -> str:
    if not isinstance(record, dict):
        raise RecordError("record is not an object")
    value = record.get("userId")
    if not isinstance(value, str) or not _USER_ID.fullmatch(value):
        raise RecordError("userId is missing or malformed")
    return value


def _duration(record: dict[str, Any]) -> float:
    duration = _number(record, "durationInSeconds") or 0.0
    if duration > MAX_DURATION_S:
        raise RecordError("durationInSeconds is longer than a record can be")
    return duration


def timing(summary_type: str, record: dict[str, Any]) -> dict[str, Any]:
    """The mapping that carries a record's start, duration and device name.

    An activity details record nests them in its `summary` object, next to `samples` and `laps` (Activity API
    6.3, the example response). The field table of that section lists them without the nesting, so a record
    with no `summary` object is read flat. Every other type is flat."""
    if summary_type == "activityDetails":
        nested = record.get("summary")
        if isinstance(nested, dict):
            return nested
    return record


def window(summary_type: str, record: dict[str, Any]) -> Window:
    """The measurement interval of a summary record of this type.

    Most summaries carry `startTimeInSeconds` and `durationInSeconds`. A pulse ox spot check has duration 0
    and its readings sit at offsets from the start (Health API 6.7), so its window spans those readings.
    Body composition and blood pressure carry `measurementTimeInSeconds`, an instant. Breathing variations
    carry only the start and end of their readings. User metrics, nutrition and hydration carry only a
    calendar date, which is local to a device whose offset is unknown here, so their window is every moment
    at which that date could be running anywhere. A record without the field its type needs cannot be
    matched against an authorization period."""
    if summary_type in INSTANT_TYPES:
        measured = _number(record, "measurementTimeInSeconds")
        if measured is None:
            raise RecordError("record has no measurement time")
        return Window(measured, measured)
    if summary_type in READINGS_TYPES:
        return _readings_window(record)
    if summary_type in DATE_TYPES:
        day = calendar_day_start(record)
        if day is None:
            raise RecordError("record has no calendarDate")
        return Window(day - _BEFORE_UTC_MIDNIGHT_S, day + _DAY_S + _AFTER_NEXT_UTC_MIDNIGHT_S)
    fields = timing(summary_type, record)
    start = _number(fields, "startTimeInSeconds")
    if start is None:
        raise RecordError("record has no measurement time")
    if record.get("onDemand") is True and record.get("timeOffsetSpo2Values"):
        return _spot_window(start, record["timeOffsetSpo2Values"])
    return Window(start, start + _duration(fields))


def calendar_day_start(record: dict[str, Any]) -> float | None:
    """UTC midnight at the start of the record's `calendarDate` (`yyyy-mm-dd`), or None if it has none."""
    value = record.get("calendarDate")
    if value is None:
        return None
    try:
        day = date.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        day = None
    if day is None:
        raise RecordError("calendarDate is not a date")
    seconds = datetime(day.year, day.month, day.day, tzinfo=UTC).timestamp()
    if not 0 <= seconds <= MAX_SECONDS:
        raise RecordError("calendarDate is outside the possible times")
    return seconds


def _readings_window(record: dict[str, Any]) -> Window:
    """From the first reading's start to the last one's end (breathing variations)."""
    readings = record.get("readings")
    if not isinstance(readings, list) or not readings:
        raise RecordError("readings is missing or empty")
    starts, ends = [], []
    for reading in readings:
        if not isinstance(reading, dict):
            raise RecordError("readings has an entry that is not an object")
        start, end = _number(reading, "startTimeInSeconds"), _number(reading, "endTimeInSeconds")
        if start is None or end is None or end < start:
            raise RecordError("a reading has no usable start and end")
        starts.append(start)
        ends.append(end)
    if max(ends) - min(starts) > MAX_DURATION_S:
        raise RecordError("readings span longer than a record can be")
    return Window(min(starts), max(ends))


def _spot_window(start: float, readings: Any) -> Window:
    if not isinstance(readings, dict):
        raise RecordError("timeOffsetSpo2Values is not a map")
    try:
        offsets = [int(offset) for offset in readings]
    except (TypeError, ValueError) as error:
        raise RecordError("timeOffsetSpo2Values has an offset that is not a number") from error
    first, last = start + min(offsets), start + max(offsets)
    if not 0 <= first <= last <= MAX_SECONDS:
        raise RecordError("timeOffsetSpo2Values has an offset outside the possible times")
    return Window(first, last + 1)  # the last reading is inside the window


def summary_lists(body: Any) -> dict[str, list[dict[str, Any]]]:
    """The body as {type: records}; raises RecordError unless every value is a list of objects."""
    if not isinstance(body, dict) or not body:
        raise RecordError("body is not a non-empty object")
    lists: dict[str, list[dict[str, Any]]] = {}
    for kind, records in body.items():
        if not _SUMMARY_TYPE.fullmatch(kind):
            raise RecordError("malformed summary type")
        if not isinstance(records, list) or not all(isinstance(record, dict) for record in records):
            raise RecordError(f"{kind} is not a list of objects")
        lists[kind] = records
    return lists


def canonical(record: dict[str, Any]) -> bytes:
    return json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def digest(record: dict[str, Any]) -> str:
    """Record digest: SHA-256 of the canonical JSON. Identical in the receiver's log and in wearable_summary."""
    return hashlib.sha256(canonical(record)).hexdigest()


def raw_key(user: str, summary_type: str, received_stamp: str, unique: str) -> str:
    return f"{RAW_PREFIX}user={user}/{summary_type}/{received_stamp}-{unique}.json"


def user_prefix(user: str) -> str:
    if not _USER_ID.fullmatch(user):
        raise RecordError("userId is malformed")
    return f"{RAW_PREFIX}user={user}/"
