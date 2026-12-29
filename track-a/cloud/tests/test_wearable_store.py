from __future__ import annotations

from datetime import UTC, datetime, timedelta

import psycopg
import pytest

from telehealth_cloud import wearable_store as store
from telehealth_cloud.garmin_record import SOURCE, digest
from telehealth_cloud.garmin_registry import Period
from telehealth_cloud.wearable_decode import decode

from .garmin_support import OTHER_USER, T0, USER, activity, body_comp, breathing, daily, epoch, sleep, user_metrics

RECEIVED = datetime(2027, 1, 15, 8, 0, tzinfo=UTC)


def adopt(conn: psycopg.Connection, summary_type: str, record: dict, received_at: datetime = RECEIVED) -> str:
    received = store.Received(record["userId"], decode(summary_type, record), record, digest(record), received_at)
    with conn.transaction():
        return store.adopt(conn, received)


def hr_offsets(conn: psycopg.Connection) -> list[int]:
    rows = conn.execute("SELECT sample_at FROM wearable_sample WHERE metric_id = 'hr_bpm' ORDER BY sample_at").fetchall()
    return [int((row[0] - store.instant(T0)).total_seconds()) for row in rows]


def test_an_identical_resend_is_a_duplicate(wearable_db):
    record = daily()

    assert adopt(wearable_db, "dailies", record) == store.INSERTED
    assert adopt(wearable_db, "dailies", dict(record), RECEIVED + timedelta(hours=1)) == store.DUPLICATE

    # the content was seen again an hour later: that is its newest sighting, and nothing else changed
    assert wearable_db.execute("SELECT count(*), max(received_at) FROM wearable_summary").fetchone() == (1, RECEIVED + timedelta(hours=1))
    assert wearable_db.execute("SELECT count(*) FROM wearable_sample").fetchone() == (3,)  # two heart rates and the day's steps


def test_a_longer_update_replaces_the_samples_and_drops_an_offset_the_new_version_lacks(wearable_db):
    adopt(wearable_db, "dailies", daily(duration=3600, hr={15: 70, 30: 72, 45: 74}))

    outcome = adopt(wearable_db, "dailies", daily(duration=7200, hr={15: 70, 30: 73}), RECEIVED + timedelta(hours=1))

    assert outcome == store.REPLACED
    assert hr_offsets(wearable_db) == [15, 30]
    assert wearable_db.execute("SELECT value FROM wearable_sample WHERE metric_id = 'hr_bpm' AND sample_at = %s", (store.instant(T0 + 30),)).fetchone() == (73.0,)
    assert wearable_db.execute("SELECT duration_s FROM wearable_summary").fetchone() == (7200,)


def test_an_older_version_arriving_late_does_not_replace_a_longer_one(wearable_db):
    adopt(wearable_db, "dailies", daily(duration=7200, hr={15: 70, 30: 73}))

    outcome = adopt(wearable_db, "dailies", daily(duration=3600, hr={15: 70, 30: 72, 45: 74}), RECEIVED + timedelta(hours=1))

    assert outcome == store.STALE
    assert hr_offsets(wearable_db) == [15, 30]
    assert wearable_db.execute("SELECT duration_s FROM wearable_summary").fetchone() == (7200,)


def test_two_versions_of_one_duration_keep_the_later_received_and_record_the_conflict(wearable_db):
    adopt(wearable_db, "dailies", daily(hr={15: 70}))

    adopted = adopt(wearable_db, "dailies", daily(hr={15: 99}), RECEIVED + timedelta(hours=1))
    late_old = adopt(wearable_db, "dailies", daily(hr={15: 71}), RECEIVED - timedelta(hours=1))

    assert (adopted, late_old) == (store.CONFLICT_ADOPTED, store.CONFLICT_KEPT)
    assert wearable_db.execute("SELECT value FROM wearable_sample WHERE metric_id = 'hr_bpm'").fetchone() == (99.0,)
    assert wearable_db.execute("SELECT adopted FROM wearable_conflict ORDER BY conflict_id").fetchall() == [("new",), ("old",)]


def test_a_sleep_record_that_got_shorter_by_a_manual_edit_replaces_the_longer_one(wearable_db):
    adopt(wearable_db, "sleeps", sleep(duration=28_000, validation="AUTO_TENTATIVE"))

    edited = adopt(wearable_db, "sleeps", sleep(duration=26_000, validation="AUTO_MANUAL"), RECEIVED + timedelta(hours=1))
    late = adopt(wearable_db, "sleeps", sleep(duration=29_000, validation="AUTO_FINAL"), RECEIVED - timedelta(hours=1))

    assert (edited, late) == (store.REPLACED, store.STALE)
    assert wearable_db.execute("SELECT duration_s, record ->> 'validation' FROM wearable_summary").fetchone() == (26_000, "AUTO_MANUAL")


def test_a_day_only_summary_is_replaced_by_the_latest_received_without_raising_a_conflict(wearable_db):
    adopt(wearable_db, "userMetrics", user_metrics(vo2Max=48.0))

    updated = adopt(wearable_db, "userMetrics", user_metrics(vo2Max=49.0), RECEIVED + timedelta(hours=1))
    late = adopt(wearable_db, "userMetrics", user_metrics(vo2Max=47.0), RECEIVED - timedelta(hours=1))

    assert (updated, late) == (store.REPLACED, store.STALE)
    assert wearable_db.execute("SELECT record ->> 'vo2Max' FROM wearable_summary WHERE summary_type = 'userMetrics'").fetchone() == ("49.0",)
    assert wearable_db.execute("SELECT count(*) FROM wearable_conflict").fetchone() == (0,)


def test_breathing_readings_with_fractional_times_and_the_same_whole_second_length_are_decided_by_receipt(wearable_db):
    first = breathing(start=T0) | {"readings": [{"variation": "FEW", "startTimeInSeconds": T0 + 0.25, "endTimeInSeconds": T0 + 300.75}]}
    revised = breathing(start=T0) | {"readings": [{"variation": "FEW", "startTimeInSeconds": T0 + 0.25, "endTimeInSeconds": T0 + 300.5}]}
    adopt(wearable_db, "breathingVariations", first, RECEIVED)

    late = adopt(wearable_db, "breathingVariations", revised, RECEIVED - timedelta(hours=1))

    assert late == store.STALE  # not a conflict: the revision arrived before the version in use
    assert wearable_db.execute("SELECT count(*) FROM wearable_conflict").fetchone() == (0,)


def test_two_devices_that_started_an_activity_together_are_two_rows_and_a_manual_edit_replaces_its_activity(wearable_db):
    assert adopt(wearable_db, "activities", activity(device="Garmin vivosmart 5")) == store.INSERTED
    assert adopt(wearable_db, "activities", activity(device="Edge 540", duration=1700)) == store.INSERTED
    assert adopt(wearable_db, "manuallyUpdatedActivities", activity(duration=1800, activityType="RUNNING")) == store.INSERTED

    shorter_edit = adopt(wearable_db, "manuallyUpdatedActivities", activity(duration=1500, activityType="RUNNING"), RECEIVED + timedelta(hours=1))

    assert shorter_edit == store.REPLACED  # a person shortened it: not a stale version, not a conflict
    assert wearable_db.execute("SELECT summary_type, count(*) FROM wearable_summary GROUP BY 1 ORDER BY 1").fetchall() == [("activities", 2), ("manuallyUpdatedActivities", 1)]
    assert wearable_db.execute("SELECT count(*) FROM wearable_conflict").fetchone() == (0,)


def test_a_body_composition_corrected_at_the_same_instant_replaces_the_earlier_weight(wearable_db):
    adopt(wearable_db, "bodyComps", body_comp(weightInGrams=75_450))

    outcome = adopt(wearable_db, "bodyComps", body_comp(weightInGrams=74_900), RECEIVED + timedelta(hours=1))

    assert outcome == store.REPLACED
    assert wearable_db.execute("SELECT record ->> 'weightInGrams' FROM wearable_summary WHERE summary_type = 'bodyComps'").fetchone() == ("74900",)


def test_the_latest_sighting_of_a_version_decides_later_comparisons_whatever_order_objects_are_read(wearable_db):
    a, b = daily(hr={15: 70}), daily(hr={15: 99})
    adopt(wearable_db, "dailies", a, RECEIVED)
    adopt(wearable_db, "dailies", a, RECEIVED + timedelta(hours=2))  # the same content sent again, later than b
    # b, received between the two sightings of a, could not be read earlier (a failed S3 read)

    outcome = adopt(wearable_db, "dailies", b, RECEIVED + timedelta(hours=1))

    assert outcome == store.CONFLICT_KEPT
    assert wearable_db.execute("SELECT value FROM wearable_sample WHERE metric_id = 'hr_bpm'").fetchone() == (70.0,)


def test_reading_the_same_two_versions_again_records_their_conflict_once(wearable_db):
    a, b = daily(hr={15: 70}), daily(hr={15: 99})
    adopt(wearable_db, "dailies", a, RECEIVED)
    assert adopt(wearable_db, "dailies", b, RECEIVED + timedelta(hours=1)) == store.CONFLICT_ADOPTED

    again = [adopt(wearable_db, "dailies", a, RECEIVED), adopt(wearable_db, "dailies", b, RECEIVED + timedelta(hours=1))]

    assert again == [store.DUPLICATE, store.DUPLICATE]
    assert wearable_db.execute("SELECT count(*) FROM wearable_conflict").fetchone() == (1,)
    assert wearable_db.execute("SELECT value FROM wearable_sample WHERE metric_id = 'hr_bpm'").fetchone() == (99.0,)


def steps_row(conn: psycopg.Connection) -> tuple:
    return conn.execute("SELECT value, quality, error_code, span_s FROM wearable_sample WHERE metric_id = 'steps'").fetchone()


def test_epoch_steps_are_the_sum_of_the_activity_types_and_incomplete_until_all_have_arrived(wearable_db):
    adopt(wearable_db, "epochs", epoch(activity="WALKING", active=600, steps=93))
    assert steps_row(wearable_db) == (None, "invalid", "EPOCH_INCOMPLETE", 900)

    adopt(wearable_db, "epochs", epoch(activity="RUNNING", active=300, steps=427))

    assert steps_row(wearable_db) == (520.0, "valid", None, 900)
    assert wearable_db.execute("SELECT count(*) FROM wearable_sample WHERE metric_id = 'steps'").fetchone() == (1,)


def test_an_updated_epoch_replaces_its_steps_instead_of_adding_to_them(wearable_db):
    adopt(wearable_db, "epochs", epoch(activity="WALKING", duration=720, active=720, steps=50))
    adopt(wearable_db, "epochs", epoch(activity="WALKING", duration=900, active=900, steps=90), RECEIVED + timedelta(minutes=5))

    assert steps_row(wearable_db) == (90.0, "valid", None, 900)


def link(conn: psycopg.Connection, *periods: tuple[str, int, int | None]) -> None:
    """The registry's periods for USER: (participant, from, to)."""
    store.sync_links(conn, [Period(SOURCE, USER, participant, "dep-1", start, end) for participant, start, end in periods])


def attributed(conn: psycopg.Connection, metric: str) -> dict[int, str]:
    rows = conn.execute(
        "SELECT sample_at, participant_id FROM wearable_sample_attributed WHERE metric_id = %s", (metric,)
    ).fetchall()
    return {int(at.timestamp()) - T0: participant for at, participant in rows}


def test_a_watch_reassigned_mid_day_splits_instants_by_time_and_drops_straddling_intervals(wearable_db):
    link(wearable_db, ("p1", T0 - 10_000, T0 + 1800), ("p2", T0 + 1800, None))
    adopt(wearable_db, "dailies", daily(start=T0, duration=3600, hr={900: 70, 1799: 71, 1800: 72, 2700: 73}, steps=500))

    assert attributed(wearable_db, "hr_bpm") == {900: "p1", 1799: "p1", 1800: "p2", 2700: "p2"}
    assert attributed(wearable_db, "steps_day") == {}  # the day's steps straddle the reassignment: nobody's


def test_an_interval_inside_one_period_is_attributed_and_data_outside_every_period_is_not(wearable_db):
    link(wearable_db, ("p1", T0, T0 + 3600))
    adopt(wearable_db, "dailies", daily(start=T0, duration=3600, hr={15: 70, 3600: 99}, steps=500))

    assert attributed(wearable_db, "steps_day") == {0: "p1"}
    assert attributed(wearable_db, "hr_bpm") == {15: "p1"}  # the period is end-exclusive
    assert wearable_db.execute("SELECT count(*) FROM wearable_sample_attributed WHERE source_user_id = %s", (OTHER_USER,)).fetchone() == (0,)


def test_one_sleep_per_night_the_manual_version_wins_otherwise_the_latest(wearable_db):
    link(wearable_db, ("p1", T0 - 100_000, None))
    adopt(wearable_db, "sleeps", sleep(start=T0, validation="AUTO_FINAL"), RECEIVED)
    adopt(wearable_db, "sleeps", sleep(start=T0 + 600, validation="MANUAL"), RECEIVED + timedelta(hours=1))
    adopt(wearable_db, "sleeps", sleep(start=T0 + 1200, validation="AUTO_FINAL"), RECEIVED + timedelta(hours=2))
    adopt(wearable_db, "sleeps", sleep(start=T0 + 90_000, validation="AUTO_FINAL", date="2027-01-16"), RECEIVED)

    rows = wearable_db.execute("SELECT calendar_date, start_time FROM wearable_sleep_effective ORDER BY calendar_date").fetchall()

    assert [(str(date), int(start.timestamp()) - T0) for date, start in rows] == [("2027-01-15", 600), ("2027-01-16", 90_000)]


def test_a_manual_sleep_correction_outside_the_period_is_nobodys_and_the_superseded_version_does_not_return(wearable_db):
    link(wearable_db, ("p1", T0 - 100_000, T0 + 30_000))
    adopt(wearable_db, "sleeps", sleep(start=T0, duration=28_000, validation="AUTO_FINAL"), RECEIVED)
    adopt(wearable_db, "sleeps", sleep(start=T0 + 600, duration=30_000, validation="MANUAL"), RECEIVED + timedelta(hours=1))  # ends after the period

    assert wearable_db.execute("SELECT count(*) FROM wearable_sleep_effective").fetchone() == (0,)


def distribution(conn: psycopg.Connection, *, user: str = USER, origin: str = "2027-01-15", start: int = T0, duration: int = 3600,
                 model: str = "lgbm-d1") -> None:
    """One stored forecast distribution whose origin day is the interval [start, start + duration)."""
    conn.execute(
        "INSERT INTO risk_distribution (source, source_user_id, origin_date, origin_start_time, origin_duration_s, baseline_bpm,"
        ' rhr_offset, probabilities, expected_rhr, p10_rhr, p90_rhr, "references", contributions, expected_reference,'
        " expected_shift, model_id, model_version, feature_set)"
        " VALUES (%s, %s, %s, %s, %s, 60, 60, %s, 60, 58, 63, '{}', '{}', '{}', '{}', %s, 'v1', 'sg-v1')",
        (SOURCE, user, origin, store.instant(start), duration, [0.05] * 20, model),
    )


def test_a_distribution_is_attributed_by_the_interval_of_its_origin_day_like_a_daily_summary(wearable_db):
    link(wearable_db, ("p1", T0 - 10_000, T0 + 1800), ("p2", T0 + 1800, None))
    distribution(wearable_db, origin="2027-01-11", start=T0 + 100, duration=900)  # inside p1
    distribution(wearable_db, origin="2027-01-12", start=T0 + 1800, duration=3600)  # inside p2
    distribution(wearable_db, origin="2027-01-13", start=T0 + 1000, duration=1000)  # straddles the reassignment: nobody's
    distribution(wearable_db, user=OTHER_USER, origin="2027-01-14", start=T0 + 100, duration=900)  # a watch with no period

    rows = wearable_db.execute("SELECT origin_date, participant_id FROM risk_distribution_attributed ORDER BY origin_date").fetchall()

    assert [(str(date), participant) for date, participant in rows] == [("2027-01-11", "p1"), ("2027-01-12", "p2")]


def test_a_distribution_follows_a_corrected_period_instead_of_keeping_the_attribution_it_was_made_under(wearable_db):
    distribution(wearable_db, start=T0, duration=3600)

    def owner() -> list[tuple]:
        return wearable_db.execute("SELECT participant_id FROM risk_distribution_attributed").fetchall()

    link(wearable_db, ("p1", T0 - 100, None))
    assert owner() == [("p1",)]
    link(wearable_db, ("p1", T0 + 10_000, None))  # the registry corrects the period: it no longer covers the day
    assert owner() == []
    link(wearable_db, ("p2", T0 - 100, None))
    assert owner() == [("p2",)]


def test_two_models_can_forecast_the_same_day_and_one_model_cannot_do_it_twice(wearable_db):
    distribution(wearable_db, model="lgbm-d1")
    distribution(wearable_db, model="other")

    assert wearable_db.execute("SELECT count(*) FROM risk_distribution").fetchone() == (2,)
    with pytest.raises(psycopg.errors.UniqueViolation):
        distribution(wearable_db, model="lgbm-d1")


def test_deleting_a_users_data_also_deletes_the_distributions_made_from_it(wearable_db):
    distribution(wearable_db, user=USER)
    distribution(wearable_db, user=OTHER_USER)

    store.delete_users(wearable_db, SOURCE, [USER])

    assert wearable_db.execute("SELECT source_user_id FROM risk_distribution").fetchall() == [(OTHER_USER,)]


def test_deleting_a_users_data_leaves_the_others(wearable_db):
    adopt(wearable_db, "dailies", daily(USER))
    adopt(wearable_db, "dailies", daily(OTHER_USER))
    wearable_db.execute("INSERT INTO wearable_loaded_object (object_key) VALUES (%s), (%s)", (f"raw/garmin/user={USER}/dailies/a.json", f"raw/garmin/user={OTHER_USER}/dailies/b.json"))

    store.delete_users(wearable_db, SOURCE, [USER])

    for table in ("wearable_summary", "wearable_sample"):
        assert wearable_db.execute(f"SELECT DISTINCT source_user_id FROM {table}").fetchall() == [(OTHER_USER,)]
    assert wearable_db.execute("SELECT object_key FROM wearable_loaded_object").fetchall() == [(f"raw/garmin/user={OTHER_USER}/dailies/b.json",)]
