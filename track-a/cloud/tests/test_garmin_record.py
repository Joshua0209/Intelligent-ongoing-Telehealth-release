from __future__ import annotations

from datetime import UTC, datetime

import pytest

from telehealth_cloud.garmin_record import MAX_SECONDS, RecordError, Window, window

from .garmin_support import T0, activity_details, body_comp, breathing, daily, user_metrics


def test_a_period_that_covers_no_time_authorizes_nothing():
    spanning = Window(T0 - 100, T0 + 100)

    assert not spanning.overlaps(T0, T0)  # registered and unregistered in the same second
    assert spanning.overlaps(T0, T0 + 1)


@pytest.mark.parametrize(
    ("valid_from", "valid_to", "expected"),
    [(T0, None, True), (T0 + 60, None, False), (T0 - 100, T0, False), (T0 - 100, T0 + 1, True)],
)
def test_a_measurement_instant_belongs_to_a_period_that_starts_at_or_before_it_and_ends_after_it(valid_from, valid_to, expected):
    assert Window(T0, T0).overlaps(valid_from, valid_to) is expected


def test_a_spot_check_is_measured_at_its_readings_not_at_its_start():
    spot = {"userId": "u", "startTimeInSeconds": T0, "durationInSeconds": 0, "onDemand": True, "timeOffsetSpo2Values": {"55740": 93, "55800": 94}}

    measured = window("pulseox", spot)

    assert (measured.start, measured.end) == (T0 + 55_740, T0 + 55_801)
    assert not measured.overlaps(T0 - 10, T0 + 3600)  # consent that ended long before the reading
    assert measured.overlaps(T0 + 3600, None)  # consent that began before it


def test_a_record_with_only_a_calendar_date_is_measured_whenever_that_date_could_be_running_anywhere():
    midnight = int(datetime(2027, 1, 15, tzinfo=UTC).timestamp())

    measured = window("userMetrics", user_metrics(date="2027-01-15"))

    assert (measured.start, measured.end) == (midnight - 14 * 3600, midnight + 86_400 + 12 * 3600)  # UTC+14 to UTC-12


def test_body_composition_is_an_instant_and_breathing_variations_span_their_readings():
    body, breathing_variations = window("bodyComps", body_comp(at=T0)), window("breathingVariations", breathing(start=T0))

    assert ((body.start, body.end), (breathing_variations.start, breathing_variations.end)) == ((T0, T0), (T0, T0 + 9000))


def test_the_type_decides_which_time_a_record_is_measured_at_so_a_stray_field_cannot_move_it():
    nutrition = {"userId": "u", "calendarDate": "2027-01-10", "startTimeInSeconds": T0}  # a date-only type with a start

    measured = window("nutrition", nutrition)

    assert not measured.overlaps(T0, None)  # it is 2027-01-10, five days before the period opens


def test_a_summary_window_is_its_start_and_duration():
    measured = window("dailies", daily(start=T0, duration=3600))

    assert (measured.start, measured.end) == (T0, T0 + 3600)


def test_activity_details_are_measured_by_the_summary_they_nest():
    measured = window("activityDetails", activity_details(start=T0, duration=900))

    assert (measured.start, measured.end) == (T0, T0 + 900)


def test_an_activity_details_record_without_a_summary_object_is_read_flat():
    flat = {"userId": "u", "startTimeInSeconds": T0, "durationInSeconds": 900}

    assert window("activityDetails", flat) == Window(T0, T0 + 900)


def test_an_activity_details_summary_with_no_start_has_no_measurement_time():
    with pytest.raises(RecordError, match="no measurement time"):
        window("activityDetails", {"userId": "u", "startTimeInSeconds": T0, "summary": {"durationInSeconds": 900}})


@pytest.mark.parametrize(
    ("summary_type", "record"),
    [
        ("dailies", {"startTimeInSeconds": 10**400}),
        ("dailies", {"startTimeInSeconds": MAX_SECONDS + 1}),
        ("dailies", {"startTimeInSeconds": T0, "durationInSeconds": -5}),
        ("dailies", {"startTimeInSeconds": T0, "durationInSeconds": 2**31}),  # more than duration_s can hold
        ("dailies", {"startTimeInSeconds": float("nan")}),
        ("pulseox", {"startTimeInSeconds": T0, "onDemand": True, "timeOffsetSpo2Values": {"soon": 90}}),
        ("dailies", {"userId": "u"}),
        ("userMetrics", {"userId": "u"}),
        ("userMetrics", {"userId": "u", "calendarDate": "2027-02-30"}),
        ("hydration", {"userId": "u", "calendarDate": 20270115}),
        ("bodyComps", {"userId": "u", "startTimeInSeconds": T0}),  # an instant has measurementTimeInSeconds
        ("breathingVariations", {"userId": "u", "calendarDate": "2027-01-15", "readings": []}),
        ("breathingVariations", {"userId": "u", "readings": [{"startTimeInSeconds": T0, "endTimeInSeconds": T0 - 1}]}),
        ("breathingVariations", {"userId": "u", "readings": [{"startTimeInSeconds": T0, "endTimeInSeconds": T0 + 2**31}]}),
    ],
)
def test_a_time_that_cannot_be_a_measurement_is_refused_rather_than_overflowing(summary_type, record):
    with pytest.raises(RecordError):
        window(summary_type, record)
