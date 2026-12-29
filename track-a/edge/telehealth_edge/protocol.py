"""USB serial protocol v2: one JSON object per line (docs/track-a/spec.md).

`parse_line` never raises. A line that is not a valid `boot` or `sample`
becomes `Rejected` with a short machine-readable reason.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from typing import Any

MAX_LINE_BYTES = 512

VALID = "valid"
INVALID = "invalid"
MISSING = "missing"

# Physical limits of the planned sensors. A value outside them is kept as
# the raw reading but marked invalid and left out of statistics.
TEMP_RANGE_C = (-40.0, 80.0)  # DHT22 operating range
RH_RANGE_PCT = (0.0, 100.0)
LIGHT_RANGE_ADC = (0, 1023)  # 10-bit ADC; 0 is a legitimate reading
DUST_RANGE_ADC = (0, 1023)  # raw ADC of the optical dust sensor; uncalibrated, never converted to a mass concentration
CO_RANGE_ADC = (0, 1023)  # raw ADC of the MQ-7 module analog output; uncalibrated, never converted to ppm
# RMS of the AC component of one ADC window from the MAX4466 mic amplifier (fixed gain, no AGC); uncalibrated, never dB.
SOUND_RANGE_ADC = (0, 1023)

_MAX_TEXT_FIELD = 64
INT64_MAX = 2**63 - 1  # SQLite's integer limit; larger values cannot be stored


@dataclass(frozen=True)
class Boot:
    firmware_version: str
    sensor_revision: str
    interval_ms: int


@dataclass(frozen=True)
class Metric:
    value: float | int | None
    # None only for a key the line does not carry (a v2 line from firmware older than 0.4.0, or 0.5.0 for sound_raw): the
    # device never reported this metric, which is different from reporting a failed read (`missing`).
    quality: str | None


NOT_REPORTED = Metric(None, None)


@dataclass(frozen=True)
class Sample:
    seq: int
    uptime_ms: int
    temp_c: Metric
    rh_pct: Metric
    light_raw: Metric
    dust_raw: Metric = NOT_REPORTED
    co_raw: Metric = NOT_REPORTED
    sound_raw: Metric = NOT_REPORTED


@dataclass(frozen=True)
class Rejected:
    reason: str


def config_version(interval_ms: int) -> str:
    if interval_ms % 1000 == 0:
        return f"sample-{interval_ms // 1000}s-v1"
    return f"sample-{interval_ms}ms-v1"


def parse_line(raw: bytes) -> Boot | Sample | Rejected:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return Rejected("invalid_utf8")
    try:
        obj = json.loads(text, parse_constant=_reject_constant)
    except (ValueError, RecursionError):
        return Rejected("invalid_json")
    if not isinstance(obj, dict):
        return Rejected("not_object")

    kind = obj.get("type")
    if kind == "boot":
        return _parse_boot(obj)
    if kind == "sample":
        return _parse_sample(obj)
    return Rejected("unknown_type")


def _reject_constant(name: str) -> Any:
    raise ValueError(f"non-finite JSON constant {name}")


def _parse_boot(obj: dict[str, Any]) -> Boot | Rejected:
    firmware = _text(obj, "firmware_version")
    sensors = _text(obj, "sensor_revision")
    interval = _non_negative_int(obj, "interval_ms")
    for field in (firmware, sensors, interval):
        if isinstance(field, Rejected):
            return field
    if interval == 0:
        return Rejected("bad_field:interval_ms")
    return Boot(firmware, sensors, interval)


def _parse_sample(obj: dict[str, Any]) -> Sample | Rejected:
    seq = _non_negative_int(obj, "seq")
    uptime = _non_negative_int(obj, "uptime_ms")
    temp = _nullable_number(obj, "temp_c", TEMP_RANGE_C)
    rh = _nullable_number(obj, "rh_pct", RH_RANGE_PCT)
    light = _nullable_number(obj, "light_raw", LIGHT_RANGE_ADC, integer=True)
    # dust_raw and co_raw came in firmware 0.4.0, sound_raw in 0.5.0; a v2 line without them is still a valid sample.
    dust = _nullable_number(obj, "dust_raw", DUST_RANGE_ADC, integer=True, optional=True)
    co = _nullable_number(obj, "co_raw", CO_RANGE_ADC, integer=True, optional=True)
    sound = _nullable_number(obj, "sound_raw", SOUND_RANGE_ADC, integer=True, optional=True)
    for field in (seq, uptime, temp, rh, light, dust, co, sound):
        if isinstance(field, Rejected):
            return field
    return Sample(seq, uptime, temp, rh, light, dust, co, sound)


def _text(obj: dict[str, Any], key: str) -> str | Rejected:
    if key not in obj:
        return Rejected(f"missing_field:{key}")
    value = obj[key]
    if not isinstance(value, str) or not value or len(value) > _MAX_TEXT_FIELD or not _is_utf8(value):
        return Rejected(f"bad_field:{key}")
    return value


def _non_negative_int(obj: dict[str, Any], key: str) -> int | Rejected:
    if key not in obj:
        return Rejected(f"missing_field:{key}")
    value = obj[key]
    # bool is an int subclass; JSON true/false must not pass as a number.
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= INT64_MAX:
        return Rejected(f"bad_field:{key}")
    return value


def _nullable_number(
    obj: dict[str, Any], key: str, limits: tuple[float, float], *, integer: bool = False, optional: bool = False
) -> Metric | Rejected:
    if key not in obj:
        return NOT_REPORTED if optional else Rejected(f"missing_field:{key}")
    value = obj[key]
    if value is None:
        return Metric(None, MISSING)
    if isinstance(value, bool) or not isinstance(value, int if integer else (int, float)):
        return Rejected(f"bad_field:{key}")
    if isinstance(value, float) and not math.isfinite(value):
        return Rejected(f"bad_field:{key}")
    if isinstance(value, int) and abs(value) > INT64_MAX:
        return Rejected(f"bad_field:{key}")
    low, high = limits
    return Metric(value, VALID if low <= value <= high else INVALID)


def _is_utf8(text: str) -> bool:
    """False for text with lone surrogates (e.g. a JSON "\\ud800" escape) that SQLite cannot bind."""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True
