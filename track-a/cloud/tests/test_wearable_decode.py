from __future__ import annotations

from datetime import UTC, datetime

import pytest

from telehealth_cloud.wearable_decode import EPOCH_INCOMPLETE, OUT_OF_RANGE, DecodeError, Sample, decode, epoch_steps

from .garmin_support import (
    T0,
    activity,
    activity_details,
    body_comp,
    breathing,
    daily,
    epoch,
    hrv,
    stress,
    user_metrics,
)


def by_metric(decoded) -> dict[str, list[Sample]]:
    grouped: dict[str, list[Sample]] = {}
    for sample in decoded.samples:
        grouped.setdefault(sample.metric_id, []).append(sample)
    return grouped


def test_heart_rate_offsets_become_samples_and_an_absent_offset_stays_absent():
    record = daily(start=T0, duration=3600, hr={15: 75, 30: 75, 3180: 76})

    samples = by_metric(decode("dailies", record))["hr_bpm"]

    assert [(sample.at - T0, sample.value, sample.quality) for sample in samples] == [
        (15, 75.0, "valid"),
        (30, 75.0, "valid"),
        (3180, 76.0, "valid"),
    ]


def test_a_null_reading_is_missing_and_never_zero():
    (sample,) = by_metric(decode("dailies", daily(hr={15: None})))["hr_bpm"]

    assert (sample.quality, sample.value, sample.error_code) == ("missing", None, None)


def test_interval_values_carry_the_length_of_their_interval():
    decoded = decode("dailies", daily(start=T0, duration=86_400, restingHeartRateInBeatsPerMinute=58, steps=4210))
    grouped = by_metric(decoded)

    assert [(s.at, s.value, s.span_s) for s in grouped["rhr_bpm"]] == [(T0, 58.0, 86_400)]
    assert [(s.at, s.value, s.span_s) for s in grouped["steps_day"]] == [(T0, 4210.0, 86_400)]
    assert all(sample.span_s == 0 for sample in grouped["hr_bpm"])


@pytest.mark.parametrize(
    ("raw", "code"),
    [(-1, "OFF_WRIST"), (-2, "LARGE_MOTION"), (-3, "NOT_ENOUGH_DATA"), (-4, "RECOVERING_FROM_EXERCISE"), (-5, "UNIDENTIFIED"), (0, OUT_OF_RANGE), (101, OUT_OF_RANGE)],
)
def test_stress_status_codes_and_impossible_levels_are_invalid_without_a_value(raw: int, code: str):
    (sample, *_) = by_metric(decode("stressDetails", stress(values={0: raw})))["stress_level"]

    assert (sample.quality, sample.value, sample.error_code) == ("invalid", None, code)


def test_a_stress_level_in_range_is_valid_and_body_battery_is_a_separate_metric():
    grouped = by_metric(decode("stressDetails", stress(start=T0, values={0: 30, 180: 45})))

    assert [(s.at - T0, s.value) for s in grouped["stress_level"]] == [(0, 30.0), (180, 45.0)]
    assert [s.value for s in grouped["body_battery"]] == [55.0]


def test_pulse_ox_all_day_and_spot_checks_are_different_metrics_and_variants():
    base = {"userId": "u", "startTimeInSeconds": T0, "timeOffsetSpo2Values": {"0": 96}}

    all_day = decode("pulseox", {**base, "durationInSeconds": 86_400, "onDemand": False})
    spot = decode("pulseox", {**base, "durationInSeconds": 0, "onDemand": True})

    assert (all_day.variant, list(by_metric(all_day))) == ("all_day", ["spo2_pct"])
    assert (spot.variant, list(by_metric(spot)), spot.duration) == ("on_demand", ["spo2_spot_pct"], 0)


def test_respiration_offsets_are_absolute_times():
    record = {"userId": "u", "startTimeInSeconds": T0, "durationInSeconds": 900, "timeOffsetEpochToBreaths": {"0": 14.63, "60": 14.4}}

    assert [(s.at, s.value) for s in decode("allDayRespiration", record).samples] == [(T0, 14.63), (T0 + 60, 14.4)]


def test_heart_rate_variability_offsets_become_samples():
    decoded = decode("hrv", hrv(start=T0, values={300: 32, 600: 24}))

    assert [(s.at, s.value, s.quality) for s in decoded.samples] == [(T0 + 300, 32.0, "valid"), (T0 + 600, 24.0, "valid")]
    assert {s.metric_id for s in decoded.samples} == {"hrv_rmssd_ms"}


def test_two_devices_worn_at_once_keep_their_activities_apart_by_device_name():
    watch, bike = decode("activities", activity(device="Garmin vivosmart 5")), decode("activityDetails", activity(device="Edge 540"))

    assert (watch.start, watch.duration, watch.variant, watch.samples) == (T0, 1800, "Garmin vivosmart 5", ())
    assert bike.variant == "Edge 540"


def test_an_activity_details_record_is_keyed_by_the_start_and_device_of_its_summary():
    decoded = decode("activityDetails", activity_details(start=T0 + 60, duration=900, device="Edge 540"))

    assert (decoded.start, decoded.duration, decoded.variant, decoded.samples) == (T0 + 60, 900, "Edge 540", ())


def test_a_value_too_large_for_a_float_is_an_invalid_reading_not_a_crash():
    (sample,) = decode("hrv", hrv(values={300: 10**400})).samples

    assert (sample.quality, sample.value, sample.error_code) == ("invalid", None, "NOT_A_NUMBER")


@pytest.mark.parametrize(
    ("summary_type", "record"),
    [
        ("hrv", hrv(values={10**12: 32})),  # an offset that lands after the year 2100
        ("dailies", daily(duration=2**31)),  # more than duration_s can hold
        ("breathingVariations", breathing() | {"readings": [{"startTimeInSeconds": T0, "endTimeInSeconds": T0 + 2**31}]}),
    ],
)
def test_a_time_or_length_the_database_cannot_hold_is_refused_by_the_decoder(summary_type, record):
    with pytest.raises(DecodeError):
        decode(summary_type, record)


def test_records_without_a_start_are_keyed_by_their_instant_their_readings_or_the_start_of_their_date():
    midnight = int(datetime(2027, 1, 15, tzinfo=UTC).timestamp())

    body, metrics, breathing_variations = decode("bodyComps", body_comp(at=T0)), decode("userMetrics", user_metrics()), decode("breathingVariations", breathing(start=T0))

    assert (body.start, body.duration, body.samples) == (T0, 0, ())
    assert (metrics.start, metrics.duration, metrics.calendar_date, metrics.samples) == (midnight, 0, "2027-01-15", ())
    assert (breathing_variations.start, breathing_variations.duration) == (T0, 9000)


@pytest.mark.parametrize(
    ("summary_type", "record"),
    [
        ("userMetrics", {"userId": "u", "vo2Max": 48.0}),
        ("userMetrics", {"userId": "u", "calendarDate": "2027-02-30"}),
        ("bodyComps", {"userId": "u", "weightInGrams": 75_450}),
        ("breathingVariations", {"userId": "u", "readings": []}),
        ("breathingVariations", {"userId": "u", "readings": [{"startTimeInSeconds": T0, "endTimeInSeconds": T0 - 1}]}),
        ("activityFiles", {"userId": "u", "startTimeInSeconds": T0, "callbackURL": "https://example.test/file"}),  # a one-time download link: not collected
    ],
)
def test_a_record_that_cannot_be_keyed_and_a_type_the_project_does_not_collect_are_refused(summary_type, record):
    with pytest.raises(DecodeError):
        decode(summary_type, record)


def test_epochs_are_keyed_by_activity_type_and_sleep_keeps_only_its_summary():
    walking, sleeping = decode("epochs", epoch(activity="WALKING")), decode("sleeps", {"startTimeInSeconds": T0, "durationInSeconds": 100, "calendarDate": "2027-01-15"})

    assert (walking.variant, walking.samples) == ("WALKING", ())
    assert (sleeping.samples, sleeping.calendar_date) == ((), "2027-01-15")


@pytest.mark.parametrize(
    "record",
    [
        {"durationInSeconds": 900},
        {"startTimeInSeconds": "soon"},
        {"startTimeInSeconds": -1},
        {"startTimeInSeconds": 10**400},
        {"startTimeInSeconds": T0, "calendarDate": "2027-02-30"},  # no such day: the database would refuse the row
        {"startTimeInSeconds": T0, "calendarDate": 20270115},
    ],
)
def test_a_record_without_a_usable_start_or_date_is_refused_before_the_database_sees_it(record):
    with pytest.raises(DecodeError):
        decode("dailies", record)


def test_an_offset_that_is_not_a_number_is_refused():
    with pytest.raises(DecodeError):
        decode("dailies", daily(hr={}) | {"timeOffsetHeartRateSamples": {"soon": 70}})


def test_an_epochs_steps_add_up_over_its_activity_types():
    walking, running = epoch(activity="WALKING", active=600, steps=93), epoch(activity="RUNNING", active=300, steps=427)

    sample = epoch_steps(T0, [walking, running])

    assert (sample.quality, sample.value, sample.span_s) == ("valid", 520.0, 900)


def test_an_epoch_whose_active_times_do_not_add_up_is_incomplete_not_a_partial_count():
    sample = epoch_steps(T0, [epoch(activity="WALKING", active=449, steps=93)])  # the running record has not arrived

    assert (sample.quality, sample.value, sample.error_code) == ("invalid", None, EPOCH_INCOMPLETE)


def test_a_shorter_record_of_the_same_epoch_is_a_partial_sync_and_does_not_count():
    partial = epoch(activity="WALKING", duration=720, active=720, steps=50)
    full = epoch(activity="WALKING", duration=900, active=900, steps=90)

    assert epoch_steps(T0, [partial, full]).value == 90.0
