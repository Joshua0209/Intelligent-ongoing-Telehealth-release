"""Builders for Garmin Health API records and a clock the tests move by hand."""

from __future__ import annotations

from typing import Any

USER = "4aacafe82427c251df9c9592d0c06768"
OTHER_USER = "9f0c1d2e3a4b5c6d7e8f9a0b1c2d3e4f"
T0 = 1_800_000_000  # a UTC second well after every period the tests open


class Clock:
    def __init__(self, now: float = T0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def daily(user: str = USER, start: int = T0, duration: int = 3600, hr: dict[int, int | None] | None = None, **fields: Any) -> dict:
    record: dict[str, Any] = {
        "userId": user,
        "summaryId": f"daily-{start}",
        "calendarDate": "2027-01-15",
        "startTimeInSeconds": start,
        "startTimeOffsetInSeconds": 28800,
        "durationInSeconds": duration,
        "steps": 120,
        "timeOffsetHeartRateSamples": {str(offset): bpm for offset, bpm in (hr or {15: 70, 30: 72}).items()},
    }
    return {**record, **fields}


def epoch(user: str = USER, start: int = T0, activity: str = "WALKING", duration: int = 900, active: int = 900, steps: int = 90) -> dict:
    return {
        "userId": user,
        "summaryId": f"epoch-{start}-{activity}",
        "activityType": activity,
        "startTimeInSeconds": start,
        "startTimeOffsetInSeconds": 28800,
        "durationInSeconds": duration,
        "activeTimeInSeconds": active,
        "steps": steps,
    }


def stress(user: str = USER, start: int = T0, values: dict[int, int] | None = None) -> dict:
    return {
        "userId": user,
        "summaryId": f"stress-{start}",
        "calendarDate": "2027-01-15",
        "startTimeInSeconds": start,
        "startTimeOffsetInSeconds": 28800,
        "durationInSeconds": 540,
        "timeOffsetStressLevelValues": {str(k): v for k, v in (values or {0: 30, 180: 45}).items()},
        "timeOffsetBodyBatteryValues": {"0": 55},
    }


def activity_details(user: str = USER, start: int = T0, duration: int = 1800, device: str = "Edge 540") -> dict:
    """An activity details record as Garmin pushes it (Activity API 6.3): start, duration and device in `summary`."""
    summary = activity(user, start, duration, device)
    return {
        "userId": user,
        "summaryId": f"{summary.pop('summaryId')}-detail",
        "activityId": summary.pop("activityId"),
        "summary": {key: value for key, value in summary.items() if key != "userId"},
        "samples": [{"startTimeInSeconds": start + 1, "heartRate": 90}],
    }


def activity(user: str = USER, start: int = T0, duration: int = 1800, device: str = "Garmin vivosmart 5", **fields: Any) -> dict:
    return {
        "userId": user,
        "summaryId": f"activity-{start}-{device}",
        "activityId": 5_001_904_988,
        "activityType": "WALKING",
        "startTimeInSeconds": start,
        "startTimeOffsetInSeconds": 28800,
        "durationInSeconds": duration,
        "deviceName": device,
        "startingLatitudeInDegree": 25.017,
        "startingLongitudeInDegree": 121.54,
        **fields,
    }


def hrv(user: str = USER, start: int = T0, values: dict[int, int] | None = None) -> dict:
    return {
        "userId": user,
        "summaryId": f"hrv-{start}",
        "calendarDate": "2027-01-15",
        "startTimeInSeconds": start,
        "startTimeOffsetInSeconds": 28800,
        "durationInSeconds": 3820,
        "lastNightAvg": 44,
        "hrvValues": {str(k): v for k, v in (values or {300: 32, 600: 24}).items()},
    }


def user_metrics(user: str = USER, date: str = "2027-01-15", **fields: Any) -> dict:
    return {"userId": user, "summaryId": f"metrics-{date}", "calendarDate": date, "vo2Max": 48.0, "fitnessAge": 32, "enhanced": True, **fields}


def body_comp(user: str = USER, at: int = T0, **fields: Any) -> dict:
    return {"userId": user, "summaryId": f"body-{at}", "measurementTimeInSeconds": at, "measurementTimeOffsetInSeconds": 28800, "weightInGrams": 75_450, **fields}


def breathing(user: str = USER, start: int = T0) -> dict:
    return {
        "userId": user,
        "summaryId": f"breathing-{start}",
        "calendarDate": "2027-01-15",
        "variation": "MINIMAL",
        "readings": [
            {"variation": "FEW", "startTimeInSeconds": start, "endTimeInSeconds": start + 300},
            {"variation": "MINIMAL", "startTimeInSeconds": start + 300, "endTimeInSeconds": start + 9000},
        ],
    }


def sleep(user: str = USER, start: int = T0, duration: int = 28_000, validation: str = "AUTO_FINAL", date: str = "2027-01-15") -> dict:
    return {
        "userId": user,
        "summaryId": f"sleep-{start}",
        "calendarDate": date,
        "startTimeInSeconds": start,
        "startTimeOffsetInSeconds": 28800,
        "durationInSeconds": duration,
        "validation": validation,
    }
