"""Station side: CODiS hourly report-day responses, validated and turned into stamp-aligned series."""
from __future__ import annotations

import json
import math
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone

import numpy as np

ENDPOINT = "https://codis.cwa.gov.tw/api/station"
# station id -> CODiS station type
STATIONS = {"466920": "cwb", "C0AH10": "auto_C0", "C0AC70": "auto_C0", "C0AC80": "auto_C0", "C0AH70": "auto_C0"}
PRIMARY_STATION = "466920"
MIN_VALID_SHARE = 0.8
TAIPEI = timezone(timedelta(hours=8))
HOUR_S = 3600
REQUEST_PAUSE_S = 1.0
MAX_RESPONSE_BYTES = 1 << 20
USER_AGENT = "Mozilla/5.0 (compatible; telehealth-course-project; sensor-station-agreement)"
FIELDS = {"temp_c": "AirTemperature", "rh_pct": "RelativeHumidity"}


def local_epoch(day: date, hour: int = 0, minute: int = 0) -> int:
    """Epoch of ``day`` at ``hour:minute`` local time; hour 24 is midnight after ``day`` (CODiS's last record)."""
    start = datetime(day.year, day.month, day.day, tzinfo=TAIPEI)
    return int((start + timedelta(hours=hour, minutes=minute)).timestamp())


def report_days(first: date, last: date) -> list[date]:
    return [first + timedelta(days=i) for i in range((last - first).days + 1)]


def stamp_grid(first: date, last: date) -> list[int]:
    """Epoch of every hourly stamp of the report days: 01:00 of ``first`` through 00:00 after ``last``."""
    return [local_epoch(day, hour) for day in report_days(first, last) for hour in range(1, 25)]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse redirects: the endpoint is fixed, and a redirect could move the request off TLS or off the host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def fetch_report_day(station_id: str, day: date) -> dict:
    """One CODiS ``report_date`` response (24 hourly records) for a station; the caller paces the requests."""
    form = {"date": f"{day.isoformat()}T00:00:00.000+08:00", "type": "report_date", "stn_ID": station_id,
            "stn_type": STATIONS[station_id], "more": "", "start": f"{day.isoformat()}T00:00:00",
            "end": f"{day.isoformat()}T23:59:59", "item": ""}
    request = urllib.request.Request(ENDPOINT, data=urllib.parse.urlencode(form).encode(), method="POST",
                                     headers={"Content-Type": "application/x-www-form-urlencoded", "User-Agent": USER_AGENT})
    with urllib.request.build_opener(_NoRedirect).open(request, timeout=30) as response:
        payload = response.read(MAX_RESPONSE_BYTES + 1)
    if len(payload) > MAX_RESPONSE_BYTES:
        raise ValueError(f"CODiS response for {station_id} {day} is larger than {MAX_RESPONSE_BYTES} bytes")
    time.sleep(REQUEST_PAUSE_S)
    return json.loads(payload)


def _number(group: dict | None) -> float | None:
    """An instantaneous value, or ``None`` when it is missing or carries a quality flag."""
    if not group:
        return None
    value, flag = group.get("Instantaneous"), group.get("Instantaneousf")
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value) if flag in (None, "") else None


def parse_report_day(payload: dict, station_id: str, day: date) -> dict[int, dict[str, float | None]]:
    """Validate one response against the frozen grid and return ``{stamp_epoch: {temp_c, rh_pct}}``."""
    metadata = payload.get("metadata") or {}
    if payload.get("code") != 200 or metadata.get("timezone") != "+08:00":
        raise ValueError(f"Unexpected CODiS response for {station_id} {day}")
    data = payload.get("data") or []
    if len(data) != 1 or data[0].get("StationID") != station_id:
        raise ValueError(f"Station mismatch or empty response for {station_id} {day}")
    rows: dict[int, dict[str, float | None]] = {}
    for record in data[0]["dts"]:
        stamp = datetime.fromisoformat(record["DataTime"])
        if stamp.tzinfo is not None and stamp.utcoffset() != TAIPEI.utcoffset(None):
            raise ValueError(f"Unexpected UTC offset in a record of {station_id} {day}")
        stamp = stamp.replace(tzinfo=TAIPEI)
        if stamp.strftime("%H:%M:%S") == "23:59:00":  # CODiS labels the 24:00 record 23:59
            stamp += timedelta(minutes=1)
        epoch = int(stamp.timestamp())
        if epoch in rows:
            raise ValueError(f"Duplicate timestamp for {station_id} {day}")
        rows[epoch] = {name: _number(record.get(group)) for name, group in FIELDS.items()}
    expected = [local_epoch(day, hour) for hour in range(1, 25)]
    if sorted(rows) != expected:
        raise ValueError(f"Incomplete hourly grid for {station_id} {day}")
    return rows


def station_arrays(days: dict[date, dict], station_id: str, stamps: list[int]) -> dict[str, np.ndarray]:
    """Series aligned to ``stamps`` (NaN for missing values) from the responses of consecutive report days."""
    merged: dict[int, dict[str, float | None]] = {}
    for day, payload in sorted(days.items()):
        merged.update(parse_report_day(payload, station_id, day))
    if sorted(merged) != sorted(stamps):
        raise ValueError(f"{station_id} does not cover the evaluation window")
    return {name: np.array([np.nan if merged[s][name] is None else merged[s][name] for s in stamps], dtype=float)
            for name in FIELDS}
