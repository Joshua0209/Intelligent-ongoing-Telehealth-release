"""Garmin Health API summaries to samples (docs/track-a/garmin-design.md, 2.3 and 2.5).

Pure functions, no I/O. A summary becomes its key (type, start, variant), its duration and the samples it
holds. Metrics, their source field and their resolution:

| metric          | summary           | field                                       | resolution |
| hr_bpm          | dailies           | timeOffsetHeartRateSamples                  | 15 s       |
| rhr_bpm         | dailies           | restingHeartRateInBeatsPerMinute            | the day    |
| steps_day       | dailies           | steps                                       | the day    |
| stress_level    | stressDetails     | timeOffsetStressLevelValues                 | 3 min      |
| body_battery    | stressDetails     | timeOffsetBodyBatteryValues                 | 3 min      |
| spo2_pct        | pulseox (all day) | timeOffsetSpo2Values                        | 1 min      |
| spo2_spot_pct   | pulseox (on demand)| timeOffsetSpo2Values                       | per spot   |
| resp_bpm        | allDayRespiration | timeOffsetEpochToBreaths                    | per epoch  |
| steps           | epochs            | steps, summed over the activity types       | 15 min     |
| hrv_rmssd_ms    | hrv               | hrvValues                                   | 5 min      |

The other summaries (sleep, body composition, user metrics, health snapshot, blood pressure, skin temperature,
nutrition, hydration, breathing variations, and the Activity API's activities, activity details, manually
updated activities and Move IQ events) are kept whole in `wearable_summary.record` and give no samples. Two
devices worn at once each produce an activity at the same start, so `deviceName` is their variant (an
activity details record carries it, and its start and duration, in its `summary` object). Some of
these records have no `startTimeInSeconds`, so the key's start is the measurement instant (body composition,
blood pressure), the first reading (breathing variations) or UTC midnight of the `calendarDate` (user
metrics, nutrition, hydration). A reading Garmin could not make is never a number: the
stress status codes -1 to -5 and a value outside the metric's range are `invalid` with an `error_code`, a
null is `missing`, and neither carries a value. An offset that is absent from a map is no row at all: the
watch had no data then, for a reason Garmin does not say.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date
from typing import Any

from telehealth_cloud.garmin_record import (
    DATE_TYPES,
    INSTANT_TYPES,
    MAX_DURATION_S,
    MAX_SECONDS,
    READINGS_TYPES,
    RecordError,
    calendar_day_start,
    timing,
)

# Summaries kept whole: they give no samples.
_WHOLE_TYPES = frozenset(
    {"sleeps", "healthSnapshot", "skinTemp", "activities", "activityDetails", "manuallyUpdatedActivities", "moveIQActivities"}
    | INSTANT_TYPES
    | DATE_TYPES
    | READINGS_TYPES
)

# metric_id -> (lowest, highest) valid value
RANGES: dict[str, tuple[float, float]] = {
    "hr_bpm": (20, 250),
    "rhr_bpm": (20, 200),
    "steps_day": (0, 200_000),
    "stress_level": (1, 100),
    "body_battery": (0, 100),
    "spo2_pct": (1, 100),
    "spo2_spot_pct": (1, 100),
    "resp_bpm": (1, 120),
    "steps": (0, 10_000),
    "hrv_rmssd_ms": (1, 1000),
}

# Garmin's stress status codes (Health API 6.5). They are not stress levels and never enter an average.
STRESS_STATUS = {
    -1: "OFF_WRIST",
    -2: "LARGE_MOTION",
    -3: "NOT_ENOUGH_DATA",
    -4: "RECOVERING_FROM_EXERCISE",
    -5: "UNIDENTIFIED",
}

EPOCH_INCOMPLETE = "EPOCH_INCOMPLETE"
OUT_OF_RANGE = "OUT_OF_RANGE"
NOT_A_NUMBER = "NOT_A_NUMBER"


class DecodeError(ValueError):
    """A record lacks a field its summary type needs."""


@dataclass(frozen=True)
class Sample:
    metric_id: str
    at: int  # UTC seconds
    value: float | None
    quality: str  # valid | invalid | missing
    error_code: str | None = None
    span_s: int = 0  # length of an interval value, 0 for an instant


@dataclass(frozen=True)
class Decoded:
    summary_type: str
    start: int
    variant: str
    duration: int
    calendar_date: str | None
    samples: tuple[Sample, ...]


def _is_finite(number: int | float) -> bool:
    try:
        return math.isfinite(number)
    except OverflowError:  # an integer too large for a float is not a reading
        return False


def _reading(metric_id: str, at: int, raw: Any, span_s: int = 0) -> Sample:
    if raw is None:
        return Sample(metric_id, at, None, "missing", None, span_s)
    if isinstance(raw, bool) or not isinstance(raw, int | float) or not _is_finite(raw):
        return Sample(metric_id, at, None, "invalid", NOT_A_NUMBER, span_s)
    if metric_id == "stress_level" and raw in STRESS_STATUS:
        return Sample(metric_id, at, None, "invalid", STRESS_STATUS[int(raw)], span_s)
    low, high = RANGES[metric_id]
    if not low <= raw <= high:
        return Sample(metric_id, at, None, "invalid", OUT_OF_RANGE, span_s)
    return Sample(metric_id, at, float(raw), "valid", None, span_s)


def _integer(record: Mapping[str, Any], field: str, *, required: bool = True) -> int:
    value = record.get(field)
    if value is None and not required:
        return 0
    if isinstance(value, bool) or not isinstance(value, int | float) or not 0 <= value <= MAX_SECONDS:
        raise DecodeError(f"{field} is missing or not a time or length in seconds")
    return int(value)


def _series(record: Mapping[str, Any], field: str, metric_id: str, start: int) -> list[Sample]:
    offsets = record.get(field)
    if offsets is None:
        return []
    if not isinstance(offsets, Mapping):
        raise DecodeError(f"{field} is not a map")
    samples = []
    for key, raw in offsets.items():
        try:
            offset = int(key)
        except (TypeError, ValueError) as error:
            raise DecodeError(f"{field} has an offset that is not a number") from error
        if not 0 <= start + offset <= MAX_SECONDS:
            raise DecodeError(f"{field} has an offset outside the possible times")
        samples.append(_reading(metric_id, start + offset, raw))
    return sorted(samples, key=lambda sample: sample.at)


def _times(summary_type: str, record: Mapping[str, Any]) -> tuple[int, int]:
    """The start and duration in seconds that key the record, from the field its type carries."""
    if summary_type in INSTANT_TYPES:
        return _integer(record, "measurementTimeInSeconds"), 0
    if summary_type in READINGS_TYPES:
        readings = record.get("readings")
        if not isinstance(readings, list) or not readings or not all(isinstance(r, Mapping) for r in readings):
            raise DecodeError("readings is missing or not a list of objects")
        start = min(_integer(reading, "startTimeInSeconds") for reading in readings)
        end = max(_integer(reading, "endTimeInSeconds") for reading in readings)
        if end < start or end - start > MAX_DURATION_S:
            raise DecodeError("readings end before they start or span longer than a record can be")
        return start, end - start
    if summary_type in DATE_TYPES:
        try:
            day = calendar_day_start(dict(record))
        except RecordError as error:
            raise DecodeError(str(error)) from error
        if day is None:
            raise DecodeError("calendarDate is missing")
        return int(day), 0
    fields = timing(summary_type, record)
    duration = _integer(fields, "durationInSeconds", required=False)
    if duration > MAX_DURATION_S:
        raise DecodeError("durationInSeconds is longer than a record can be")
    return _integer(fields, "startTimeInSeconds"), duration


def decode(summary_type: str, record: Mapping[str, Any]) -> Decoded:
    start, duration = _times(summary_type, record)
    calendar_date = record.get("calendarDate")
    if calendar_date is not None:
        try:
            calendar_date = date.fromisoformat(calendar_date).isoformat()
        except (TypeError, ValueError) as error:
            raise DecodeError("calendarDate is not a date") from error
    variant = ""
    samples: list[Sample] = []
    if summary_type == "dailies":
        samples += _series(record, "timeOffsetHeartRateSamples", "hr_bpm", start)
        for field, metric in (("restingHeartRateInBeatsPerMinute", "rhr_bpm"), ("steps", "steps_day")):
            if record.get(field) is not None:
                samples.append(_reading(metric, start, record[field], duration))
    elif summary_type == "epochs":
        activity = record.get("activityType")
        variant = activity if isinstance(activity, str) and activity else "UNKNOWN"
    elif summary_type == "stressDetails":
        samples += _series(record, "timeOffsetStressLevelValues", "stress_level", start)
        samples += _series(record, "timeOffsetBodyBatteryValues", "body_battery", start)
    elif summary_type == "pulseox":
        on_demand = record.get("onDemand") is True
        variant = "on_demand" if on_demand else "all_day"
        samples += _series(record, "timeOffsetSpo2Values", "spo2_spot_pct" if on_demand else "spo2_pct", start)
    elif summary_type == "allDayRespiration":
        samples += _series(record, "timeOffsetEpochToBreaths", "resp_bpm", start)
    elif summary_type == "hrv":
        samples += _series(record, "hrvValues", "hrv_rmssd_ms", start)
    elif summary_type in ("activities", "activityDetails"):
        device = timing(summary_type, record).get("deviceName")
        variant = device if isinstance(device, str) else ""
    elif summary_type not in _WHOLE_TYPES:
        raise DecodeError(f"summary type {summary_type!r} is not collected")
    return Decoded(summary_type, start, variant, duration, calendar_date, tuple(samples))


def epoch_steps(start: int, records: Iterable[Mapping[str, Any]]) -> Sample:
    """The steps of one 15-minute epoch from all its activity-type records.

    Each activity type is its own record and all of them carry the epoch's duration. Only the records of the
    longest duration count: a shorter one is a partial sync that the longer replaced, or an activity type a
    multi-device merge left behind. The active times of the counted records must add up to that duration
    (Health API 6.2); if they do not, a record is still missing or stale and the epoch's steps are invalid."""
    rows = [(_integer(record, "durationInSeconds"), record) for record in records]
    longest = max(duration for duration, _ in rows)
    counted = [record for duration, record in rows if duration == longest]
    active = [record.get("activeTimeInSeconds") for record in counted]
    steps = [record.get("steps") for record in counted]
    numbers = [*active, *steps]
    if any(isinstance(n, bool) or not isinstance(n, int | float) for n in numbers) or sum(active) != longest:
        return Sample("steps", start, None, "invalid", EPOCH_INCOMPLETE, longest)
    return _reading("steps", start, sum(steps), longest)
