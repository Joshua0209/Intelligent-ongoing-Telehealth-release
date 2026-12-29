"""Synthetic sensor snapshots and CODiS responses for the tests; nothing here reads real data."""
from __future__ import annotations

import math
from collections.abc import Callable
from datetime import date

from . import sensor, station, study


def diurnal(mean: float, amplitude: float, peak_hour: float = 15.0, shift_s: int = 0) -> Callable[[int], float]:
    """A smooth daily cycle of the local clock that peaks at ``peak_hour``; ``shift_s`` delays it."""
    def value(epoch: int) -> float:
        hours = ((epoch - shift_s + study.UTC_OFFSET_S) % 86400) / 3600
        return mean + amplitude * math.sin(2 * math.pi * (hours - peak_hour + 6) / 24)
    return value


def codis_payload(station_id: str, day: date, temp_of: Callable[[int], float | None],
                  rh_of: Callable[[int], float | None], flagged_hours: tuple[int, ...] = ()) -> dict:
    records = []
    for hour in range(1, 25):
        epoch = station.local_epoch(day, hour)
        label = f"{day.isoformat()}T23:59:00" if hour == 24 else f"{day.isoformat()}T{hour:02d}:00:00"
        flag = 6 if hour in flagged_hours else None
        records.append({"DataTime": label,
                        "AirTemperature": {"Instantaneous": temp_of(epoch), "Instantaneousf": flag},
                        "RelativeHumidity": {"Instantaneous": rh_of(epoch), "Instantaneousf": None}})
    return {"code": 200, "message": "", "metadata": {"count": 24, "timezone": "+08:00"},
            "data": [{"StationID": station_id, "dts": records}]}


def station_payloads(temp_of: Callable[[str, int], float | None], rh_of: Callable[[str, int], float | None]) -> dict:
    """``{station_id: {day: payload}}`` for the whole evaluation window."""
    return {sid: {day: codis_payload(sid, day, lambda e, s=sid: temp_of(s, e), lambda e, s=sid: rh_of(s, e))
                  for day in station.report_days(study.FIRST_DAY, study.LAST_DAY)}
            for sid in station.STATIONS}


def sensor_snapshot(devices: dict[str, tuple[Callable[[int], float], Callable[[int], float]]], *,
                    requested: tuple[str, ...] | None = None,
                    samples_per_bucket: Callable[[str, int], int] = lambda device, bucket: 60,
                    missing: Callable[[str, int], bool] = lambda device, bucket: False) -> dict:
    """Five-minute buckets over the protocol window for each device, in the ``insight_pi_5m`` snapshot layout.

    ``requested`` lists the devices the fetch asked for (default: those with data), so a requested device
    that sent nothing can be told apart from a snapshot that never asked for it.
    """
    start, end = study.sensor_window()
    rows = []
    for device, (temp_of, rh_of) in devices.items():
        for bucket in range(start, end, sensor.BUCKET_SECONDS):
            if missing(device, bucket):
                continue
            n = samples_per_bucket(device, bucket)
            middle = bucket + sensor.BUCKET_SECONDS // 2
            rows.append([device, "temp_c", bucket, temp_of(middle) * n, n, n])
            rows.append([device, "rh_pct", bucket, rh_of(middle) * n, n, n])
    return sensor.snapshot_payload(rows, list(devices if requested is None else requested), start, end)
