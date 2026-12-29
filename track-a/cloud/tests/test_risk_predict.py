"""The forecast's input: what is read of a participant's days, and the lock a writer of forecasts takes."""

from __future__ import annotations

import threading
import time
from datetime import UTC, date, datetime, timedelta

import psycopg
import pytest

from telehealth_cloud import wearable_loader
from telehealth_cloud import wearable_store as store
from telehealth_cloud.garmin_record import SOURCE, digest
from telehealth_cloud.garmin_registry import Period
from telehealth_cloud.risk.predict import load_days
from telehealth_cloud.wearable_decode import decode

from .garmin_support import OTHER_USER, USER, daily, sleep

KEY = (USER, "p1")  # a series is one participant on one watch
START = datetime(2027, 1, 1, tzinfo=UTC)
AS_OF = date(2027, 1, 15)  # day 14 of the series
RECEIVED = datetime(2027, 1, 20, 8, 0, tzinfo=UTC)


def adopt(conn: psycopg.Connection, summary_type: str, record: dict, received_at: datetime = RECEIVED) -> None:
    received = store.Received(record["userId"], decode(summary_type, record), record, digest(record), received_at)
    with conn.transaction():
        store.adopt(conn, received)


def at(day: int) -> int:
    return int(START.timestamp()) + day * 86_400


def iso(day: int) -> str:
    return (START + timedelta(days=day)).date().isoformat()


def put_day(conn, day: int, *, rhr=60, steps=1000, stress=30, user=USER, received_at=RECEIVED) -> None:
    record = daily(
        user, start=at(day), duration=86_400, calendarDate=iso(day),
        restingHeartRateInBeatsPerMinute=rhr, steps=steps, averageStressLevel=stress,
    )
    adopt(conn, "dailies", record, received_at)


def put_sleep(conn, day: int, hours: float, user=USER) -> None:
    adopt(conn, "sleeps", sleep(user, start=at(day) - 3600, duration=int(hours * 3600), date=iso(day)))


def put_series(conn, days: int = 15, *, last_rhr=62, user=USER) -> None:
    """RHR 60 every day and `last_rhr` on the last: with the short windows the last day is 2 bpm above its baseline."""
    for day in range(days):
        put_day(conn, day, rhr=last_rhr if day == days - 1 else 60, user=user)


def authorize(conn, *, user=USER, participant="p1", until: int | None = None) -> None:
    store.sync_links(conn, [Period(SOURCE, user, participant, "dep-1", at(0) - 10_000, until)])


def test_only_what_the_authorization_periods_cover_is_read(wearable_db):
    authorize(wearable_db, until=at(10))  # days 0 to 9 are inside; day 10 starts when the period ends
    put_series(wearable_db)
    put_series(wearable_db, user=OTHER_USER)  # a watch nobody is authorized for

    days, intervals = load_days(wearable_db, date(2027, 1, 1), AS_OF)

    assert list(days) == [KEY]
    assert sorted(days[KEY]) == [date(2027, 1, 1) + timedelta(k) for k in range(10)]
    assert set(intervals) == {(KEY, day) for day in days[KEY]}
    assert intervals[KEY, date(2027, 1, 1)] == (START, 86_400)


def test_a_watch_handed_to_the_next_participant_does_not_carry_the_days_of_the_one_before(wearable_db):
    store.sync_links(wearable_db, [
        Period(SOURCE, USER, "p1", "dep-1", at(0) - 10_000, at(5)),  # days 0 to 4
        Period(SOURCE, USER, "p2", "dep-1", at(5), None),  # day 5 on
    ])
    put_series(wearable_db, 10)

    days, intervals = load_days(wearable_db, date(2027, 1, 1), AS_OF)

    first, second = (USER, "p1"), (USER, "p2")
    assert sorted(days) == [first, second]
    assert sorted(days[first]) == [date(2027, 1, 1) + timedelta(k) for k in range(5)]
    assert sorted(days[second]) == [date(2027, 1, 1) + timedelta(k) for k in range(5, 10)]
    assert {key for key, _ in intervals} == {first, second}


def test_the_newest_copy_of_a_corrected_day_is_the_one_read(wearable_db):
    authorize(wearable_db)
    put_day(wearable_db, 0, rhr=60)
    put_day(wearable_db, 0, rhr=65, received_at=RECEIVED + timedelta(hours=1))

    days, _ = load_days(wearable_db, date(2027, 1, 1), date(2027, 1, 1))

    assert days[KEY][date(2027, 1, 1)].rhr == 65.0


def test_the_nights_sleep_is_read_with_its_day(wearable_db):
    authorize(wearable_db)
    put_day(wearable_db, 0)
    put_sleep(wearable_db, 0, 7.5)
    put_day(wearable_db, 1)
    put_sleep(wearable_db, 1, 0.0)  # a record of no sleep is not a night's sleep

    days, _ = load_days(wearable_db, date(2027, 1, 1), date(2027, 1, 2))

    assert days[KEY][date(2027, 1, 1)].sleep_hours == pytest.approx(7.5)
    assert days[KEY][date(2027, 1, 2)].sleep_hours is None


def test_values_outside_the_valid_range_are_unknown_not_clipped(wearable_db):
    authorize(wearable_db)
    put_day(wearable_db, 0, rhr=250, steps=500, stress=-1)  # a resting rate of 250 and Garmin's "no reading" stress
    put_day(wearable_db, 1, rhr=60, steps=500, stress=40)

    days, _ = load_days(wearable_db, date(2027, 1, 1), date(2027, 1, 2))

    first, second = days[KEY][date(2027, 1, 1)], days[KEY][date(2027, 1, 2)]
    assert (first.rhr, first.stress, first.steps) == (None, None, 500.0)
    assert (second.rhr, second.stress) == (60.0, 40.0)


def test_a_writer_waits_for_the_loaders_lock_and_goes_ahead_when_it_is_released(wearable_db, database_url):
    entered: list[bool] = []

    def write() -> None:
        with psycopg.connect(database_url, autocommit=True) as mine, wearable_loader.exclusive(mine, wait=True):
            entered.append(True)

    with psycopg.connect(database_url, autocommit=True) as other:
        other.execute("SELECT pg_advisory_lock(%s)", (wearable_loader._LOADER_LOCK,))
        writer = threading.Thread(target=write)
        writer.start()
        try:
            time.sleep(0.5)
            assert writer.is_alive() and not entered
        finally:
            other.execute("SELECT pg_advisory_unlock(%s)", (wearable_loader._LOADER_LOCK,))
            writer.join(timeout=20)

    assert not writer.is_alive() and entered == [True]
