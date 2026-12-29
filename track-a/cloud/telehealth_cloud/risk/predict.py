"""`telehealth-cloud wearable predict`: forecast the distribution of tomorrow's RHR for every participant and store it.

Reads the participants' daily values only through the attributed views (`wearable_summary_attributed` and
`wearable_sleep_effective`), so what goes into a forecast is what the participant's authorization periods cover and
nothing else; the base tables, which hold the rest, are not read. Runs where the other wearable commands run (a
one-off task that reaches the telemetry database), once a day. Nothing here is logged per participant.

A daily summary is the origin of a forecast when it is attributed and the model can forecast from it (it has an RHR
the wear check accepts and enough history). Several origins are forecast per run (`days`), so a late or corrected
summary is picked up by the next run, which replaces the rows it already wrote (the key holds the model, so another
model's rows are not touched). Whatever writes forecasts back takes the loader's lock (`wearable_loader.exclusive`),
so a withdrawal that deletes a participant's rows never runs between the writer's check and its write.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime, timedelta

import psycopg
from psycopg.types.json import Jsonb

from telehealth_cloud.garmin_record import SOURCE
from telehealth_cloud.risk.distribution import DistributionForecast, DistributionForecaster
from telehealth_cloud.risk.features import Day, day_from_garmin
from telehealth_cloud.wearable_decode import RANGES
from telehealth_cloud.wearable_loader import exclusive

MAX_SLEEP_HOURS = 24.0  # a record of no sleep at all is not a night's sleep, and a day has 24 hours

_DAILIES = """
SELECT DISTINCT ON (source_user_id, participant_id, calendar_date)
       source_user_id, participant_id, calendar_date, start_time, duration_s,
       record ->> 'restingHeartRateInBeatsPerMinute', record ->> 'steps', record ->> 'averageStressLevel'
  FROM wearable_summary_attributed
 WHERE source = %s AND summary_type = 'dailies' AND calendar_date BETWEEN %s AND %s
 ORDER BY source_user_id, participant_id, calendar_date, received_at DESC
"""
_SLEEPS = """
SELECT source_user_id, participant_id, calendar_date, duration_s
  FROM wearable_sleep_effective
 WHERE source = %s AND calendar_date BETWEEN %s AND %s
"""
# The row is written only while the Garmin account still has a period in the registry's mirror: a withdrawal that
# deleted the user's data between reading and writing leaves nothing to attach a forecast to. One row per origin day
# and model; running a model again for the same day replaces the row.
_WRITE = """
INSERT INTO risk_distribution (source, source_user_id, origin_date, origin_start_time, origin_duration_s, baseline_bpm,
                               rhr_offset, probabilities, expected_rhr, p10_rhr, p90_rhr, "references", contributions,
                               expected_reference, expected_shift, personal_days, features, model_id, model_version,
                               feature_set, history_days, trained_history_days)
SELECT %(source)s, %(user)s, %(origin)s, %(start)s, %(duration)s, %(baseline)s, %(offset)s, %(probabilities)s,
       %(expected)s, %(p10)s, %(p90)s, %(references)s, %(contributions)s, %(expected_reference)s, %(expected_shift)s,
       %(personal_days)s, %(features)s, %(model_id)s, %(model_version)s, %(feature_set)s, %(history_days)s,
       %(trained_history_days)s
 WHERE EXISTS (SELECT 1 FROM wearable_link WHERE source = %(source)s AND source_user_id = %(user)s)
ON CONFLICT (source, source_user_id, origin_date, model_id) DO UPDATE SET
  origin_start_time = EXCLUDED.origin_start_time, origin_duration_s = EXCLUDED.origin_duration_s,
  baseline_bpm = EXCLUDED.baseline_bpm, rhr_offset = EXCLUDED.rhr_offset, probabilities = EXCLUDED.probabilities,
  expected_rhr = EXCLUDED.expected_rhr, p10_rhr = EXCLUDED.p10_rhr, p90_rhr = EXCLUDED.p90_rhr,
  "references" = EXCLUDED."references", contributions = EXCLUDED.contributions,
  expected_reference = EXCLUDED.expected_reference, expected_shift = EXCLUDED.expected_shift,
  personal_days = EXCLUDED.personal_days, features = EXCLUDED.features, model_version = EXCLUDED.model_version,
  feature_set = EXCLUDED.feature_set, history_days = EXCLUDED.history_days,
  trained_history_days = EXCLUDED.trained_history_days, generated_at = now()
"""


@dataclass(frozen=True)
class Planned:
    """A forecast with what is needed to store it: whose it is, and the interval of the origin day's summary."""

    user: str
    start_time: datetime
    duration_s: int
    forecast: DistributionForecast


@dataclass
class PredictReport:
    users: int = 0  # watches with attributed days in the window
    forecast: int = 0  # origin days forecast
    skipped: int = 0  # origin days that could not be: no accepted RHR, or too little history
    short: int = 0  # origin days forecast on fewer days of history than the model was trained to need
    rows: int = 0  # rows written, one per origin day


def _number(text: str | None, low: float, high: float) -> float | None:
    """A number out of a Garmin record, or None when it is absent, not a number or outside the metric's valid range."""
    try:
        value = float(text) if text is not None else None
    except ValueError:
        return None
    return value if value is not None and math.isfinite(value) and low <= value <= high else None


def load_days(
    conn: psycopg.Connection, first: date, last: date, source: str = SOURCE
) -> tuple[dict[tuple[str, str], dict[date, Day]], dict[tuple[tuple[str, str], date], tuple[datetime, int]]]:
    """Each attributed watch's days between `first` and `last` (Garmin calendar dates), and the interval of the daily
    summary of each day, which is what a forecast made from that day is attributed by.

    A series belongs to one participant on one watch: `(source_user_id, participant_id)`. When a watch is handed to
    the next participant, the days of the one before are not part of the new participant's history."""
    values: dict[tuple[tuple[str, str], date], dict[str, float | None]] = {}
    intervals: dict[tuple[tuple[str, str], date], tuple[datetime, int]] = {}
    for user, participant, day, start, duration, rhr, steps, stress in conn.execute(_DAILIES, (source, first, last)).fetchall():
        key = (user, participant)
        intervals[key, day] = (start, duration)
        values.setdefault((key, day), {}).update(
            rhr=_number(rhr, *RANGES["rhr_bpm"]),
            steps=_number(steps, *RANGES["steps_day"]),
            stress=_number(stress, *RANGES["stress_level"]),
        )
    for user, participant, day, duration in conn.execute(_SLEEPS, (source, first, last)).fetchall():
        hours = duration / 3600
        values.setdefault(((user, participant), day), {})["sleep_hours"] = hours if 0 < hours <= MAX_SLEEP_HOURS else None
    days: dict[tuple[str, str], dict[date, Day]] = {}
    for (key, day), found in sorted(values.items()):
        days.setdefault(key, {})[day] = day_from_garmin(
            rhr=found.get("rhr"), steps=found.get("steps"), sleep_hours=found.get("sleep_hours"), stress=found.get("stress")
        )
    return days, intervals


def is_short(forecast: DistributionForecast) -> bool:
    """Whether the forecast rests on fewer days of history than its model was trained to need."""
    return forecast.history_days is not None and forecast.trained_history_days is not None and forecast.history_days < forecast.trained_history_days


def plan_forecasts(
    conn: psycopg.Connection, forecaster: DistributionForecaster, *, as_of: date, days: int = 7
) -> tuple[list[Planned], PredictReport]:
    """Forecast the `days` origin days that end on `as_of` for every attributed watch. Reads; writes nothing."""
    if days < 1:
        raise ValueError("days must be at least 1")
    first_origin = as_of - timedelta(days - 1)
    series, intervals = load_days(conn, first_origin - timedelta(forecaster.lookback_days), as_of)
    report, planned = PredictReport(users=len(series)), []
    for key, user_days in series.items():  # one participant on one watch
        user = key[0]
        for k in range(days):
            origin = first_origin + timedelta(k)
            if (key, origin) not in intervals:
                continue
            forecast = forecaster.forecast(user_days, origin)
            if forecast is None:
                report.skipped += 1
                continue
            report.forecast += 1
            report.short += is_short(forecast)
            planned.append(Planned(user, *intervals[key, origin], forecast))
    return planned, report


def write_forecasts(conn: psycopg.Connection, forecaster: DistributionForecaster, planned: list[Planned], source: str = SOURCE) -> int:
    """Store the forecasts, replacing the rows of the same model and day. Returns the number of rows written.

    Under the loader's lock, so a participant's withdrawal deletes either before this runs (and the check in the
    statement finds no period) or after it (and deletes the rows). `conn` must be in autocommit mode."""
    written = 0
    with exclusive(conn, wait=True), conn.transaction():
        for item in planned:
            forecast = item.forecast
            written += conn.execute(
                _WRITE,
                {
                    "source": source, "user": item.user, "origin": forecast.origin, "start": item.start_time,
                    "duration": item.duration_s, "baseline": forecast.baseline_bpm, "offset": forecast.rhr_offset,
                    "probabilities": forecast.probabilities, "expected": forecast.expected_rhr, "p10": forecast.p10_rhr,
                    "p90": forecast.p90_rhr, "references": Jsonb(forecast.references),
                    "contributions": Jsonb(forecast.contributions), "expected_reference": Jsonb(forecast.expected_reference),
                    "expected_shift": Jsonb(forecast.expected_shift), "personal_days": forecast.personal_days,
                    "features": Jsonb(forecast.features), "model_id": forecaster.model_id,
                    "model_version": forecaster.model_version, "feature_set": forecaster.feature_set,
                    "history_days": forecast.history_days, "trained_history_days": forecast.trained_history_days,
                },
            ).rowcount
    return written


def predict(conn: psycopg.Connection, forecaster: DistributionForecaster, *, as_of: date, days: int = 7, source: str = SOURCE) -> PredictReport:
    planned, report = plan_forecasts(conn, forecaster, as_of=as_of, days=days)
    report.rows = write_forecasts(conn, forecaster, planned, source)
    return report


def describe(report: PredictReport) -> str:
    text = f"participants {report.users}, origin days forecast {report.forecast}, skipped {report.skipped}, rows written {report.rows}"
    if report.short:
        text += f"; {report.short} of the forecasts rest on fewer days of history than the model was trained to need"
    return text
