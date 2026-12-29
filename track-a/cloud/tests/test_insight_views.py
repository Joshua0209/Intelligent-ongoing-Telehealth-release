"""The insight views (migration 012): what a series is, which Pi samples count, how a watch value is attributed, what a
local day and "usual" mean, and that the dashboard role reads them without reaching anything else.

Every check runs on a few hand-placed rows, so a wrong day boundary or a baseline that includes its own day shows up as
a different number, not as a different shape."""

from __future__ import annotations

import json
import statistics
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from telehealth_cloud.cli import main
from telehealth_cloud.db import CONTROL_MIGRATIONS, READER_ROLE
from telehealth_cloud.wearable_decode import RANGES

from .conftest import scratch_database
from .insight_demo import PARTICIPANTS, UNOS, _check_local, require_empty, require_local_connection, seed_demo
from .insight_rows import link, put_pi, put_sleep, put_watch

PASSWORD = "insight-test-pw"
START = datetime(2026, 12, 1, tzinfo=UTC)
# Local midnight (UTC+8) of 2026-12-02 is 2026-12-01 16:00 UTC.
LOCAL_DAY_ONE = datetime(2026, 12, 1, 16, tzinfo=UTC)


def series(conn: psycopg.Connection, where: str = "true") -> list[tuple]:
    return conn.execute(f"SELECT source, subject_id, metric_id, at, value FROM insight_series WHERE {where} ORDER BY at, metric_id").fetchall()


def test_a_local_day_is_a_calendar_day_in_taipei(db: psycopg.Connection):
    days = [
        db.execute("SELECT insight_local_day(%s)", (at,)).fetchone()[0]
        for at in (datetime(2026, 12, 10, 15, 59, 59, tzinfo=UTC), datetime(2026, 12, 10, 16, tzinfo=UTC))
    ]
    assert days == [date(2026, 12, 10), date(2026, 12, 11)]


def test_the_usual_is_the_median_of_the_values_and_exists_from_seven_of_them(db: psycopg.Connection):
    usual = [db.execute("SELECT insight_baseline(%s::double precision[])", ([float(v) for v in values],)).fetchone()[0] for values in (
        [], [50.0] * 6, [50, 51, 52, 53, 54, 55, 100], [1.0, 2, 3, 4, 100, 200, 300, 400],
    )]
    assert usual == [None, None, 53, 52]  # 7 values: the middle one; 8 values: the mean of the two in the middle


def test_the_catalog_lists_every_pi_and_wearable_metric_once_and_marks_adc_counts_as_not_comparable(db: psycopg.Connection):
    rows = db.execute("SELECT metric_id, source, comparable, display, grain FROM insight_metric").fetchall()
    ids = [row[0] for row in rows]
    assert len(ids) == len(set(ids)), "a metric id names one source, so a dashboard can filter on the id alone"
    pi = {row[0] for row in db.execute("SELECT metric_id FROM metric_catalog").fetchall()}
    assert {row[0] for row in rows if row[1] == "pi"} == pi
    assert {row[0] for row in rows if row[1] == "watch"} == set(RANGES) | {"rhr_delta", "sleep_h", "sleep_score"}
    by_id = {row[0]: row for row in rows}
    assert [by_id[m][2] for m in ("temp_c", "rh_pct")] == [True, True]
    for adc in ("light_raw", "dust_raw", "co_raw", "sound_raw"):
        assert by_id[adc][2] is False and "不可跨 Pi 比" in by_id[adc][3]
    assert {by_id[m][4] for m in ("rhr_bpm", "rhr_delta", "steps_day", "sleep_h", "sleep_score")} == {"day"}


def test_a_pi_metric_nobody_labelled_still_appears_as_not_comparable():
    for url in scratch_database("insight_cat", None):
        with psycopg.connect(url) as conn:  # not autocommit: the new catalog row is rolled back with the connection
            conn.execute("INSERT INTO metric_catalog VALUES ('pm25_raw', 'Fine dust', 'raw_count', 0, 1023, ARRAY['avg'])")
            row = conn.execute("SELECT label, unit, comparable, display FROM insight_metric WHERE metric_id = 'pm25_raw'").fetchone()
            conn.rollback()
        assert row == ("Fine dust", "raw_count", False, "Fine dust（ADC，不可跨 Pi 比）")


def test_pi_series_keep_only_valid_samples_on_the_pi_clock(db: psycopg.Connection):
    put_pi(db, "uno-1", START, "temp_c", 24.0, seq=1)
    put_pi(db, "uno-1", START + timedelta(seconds=60), "temp_c", 25.0, basis="cloud_received", seq=2)
    put_pi(db, "uno-1", START + timedelta(seconds=120), "temp_c", None, quality="missing", seq=3)
    put_pi(db, "uno-1", START + timedelta(seconds=180), "rh_pct", 55.0, seq=4)
    assert series(db, "source = 'pi'") == [
        ("pi", "uno-1", "temp_c", START, 24.0),
        ("pi", "uno-1", "rh_pct", START + timedelta(seconds=180), 55.0),
    ]


def test_watch_series_belong_to_the_participant_whose_period_holds_them(db: psycopg.Connection, wearable_db: psycopg.Connection):
    link(wearable_db, "u1", "p-1", START, START + timedelta(days=1))
    link(wearable_db, "u2", "p-2", START)
    put_watch(wearable_db, "u1", "hr_bpm", START + timedelta(hours=1), 70)  # inside
    put_watch(wearable_db, "u1", "hr_bpm", START - timedelta(hours=1), 71)  # before the period
    put_watch(wearable_db, "u1", "hr_bpm", START + timedelta(days=1, hours=1), 72)  # after it
    put_watch(wearable_db, "u1", "steps", START + timedelta(days=1) - timedelta(minutes=5), 40, span=900)  # straddles the end
    put_watch(wearable_db, "u1", "hr_bpm", START + timedelta(hours=2), None, quality="invalid")  # not a reading
    put_watch(wearable_db, "u2", "hr_bpm", START + timedelta(hours=1), 80)
    assert series(db, "source = 'watch'") == [
        ("watch", "p-1", "hr_bpm", START + timedelta(hours=1), 70),
        ("watch", "p-2", "hr_bpm", START + timedelta(hours=1), 80),
    ]


def test_a_night_is_the_version_in_use_with_the_date_it_ends_on(db: psycopg.Connection, wearable_db: psycopg.Connection):
    link(wearable_db, "u1", "p-1", START)
    night = datetime(2026, 12, 2, 15, tzinfo=UTC)  # 23:00 local
    put_sleep(wearable_db, "u1", night, 7.5, date(2026, 12, 3), 80)
    put_sleep(wearable_db, "u1", night + timedelta(days=1), 6, date(2026, 12, 4), None)
    put_sleep(wearable_db, "u9", night, 5, date(2026, 12, 3), 50)  # a watch nobody is linked to
    rows = db.execute("SELECT participant_id, day, sleep_start, sleep_end, sleep_h, sleep_score FROM insight_sleep ORDER BY day").fetchall()
    assert rows == [
        ("p-1", date(2026, 12, 3), night, night + timedelta(hours=7.5), 7.5, 80),
        ("p-1", date(2026, 12, 4), night + timedelta(days=1), night + timedelta(days=1, hours=6), 6.0, None),
    ]
    # Sleep values sit at the local midnight of the day the night ends on; a night without a score has no score row.
    assert series(db, "metric_id LIKE 'sleep_%'") == [
        ("watch", "p-1", "sleep_h", datetime(2026, 12, 2, 16, tzinfo=UTC), 7.5),
        ("watch", "p-1", "sleep_score", datetime(2026, 12, 2, 16, tzinfo=UTC), 80),
        ("watch", "p-1", "sleep_h", datetime(2026, 12, 3, 16, tzinfo=UTC), 6.0),
    ]


def days_of(conn: psycopg.Connection, source: str, subject: str, since: date, metric: str | None = None) -> dict:
    conn.execute("CALL insight_refresh_pi_day(0, '{\"days\": 3650}')")  # the job's work, on rows the test just placed
    rows = conn.execute("SELECT metric_id, day, value, n, baseline, delta FROM insight_day(%s, ARRAY[%s], %s)", (source, subject, since)).fetchall()
    return {(m, d): (v, n, b, dl) for m, d, v, n, b, dl in rows if metric in (None, m)}


def test_the_day_boundary_assigns_samples_to_the_correct_local_day(db: psycopg.Connection):
    put_pi(db, "uno-1", datetime(2026, 12, 10, 15, 59, 59, tzinfo=UTC), "temp_c", 10.0, seq=1)  # 12-10 23:59:59 local
    put_pi(db, "uno-1", datetime(2026, 12, 10, 16, tzinfo=UTC), "temp_c", 30.0, seq=2)  # 12-11 00:00:00 local
    days = days_of(db, "pi", "uno-1", date(2026, 12, 10), "temp_c")
    assert {day: values[:2] for (_, day), values in days.items()} == {date(2026, 12, 10): (10.0, 1), date(2026, 12, 11): (30.0, 1)}


def test_the_usual_is_the_previous_fourteen_calendar_days_and_needs_seven_of_them(db: psycopg.Connection):
    """Daily means 1..20 on 12-01..12-20, except 12-04 to 12-06 which have no data."""
    for number in range(1, 21):
        if number in (4, 5, 6):
            continue
        put_pi(db, "uno-1", datetime(2026, 11, 30, 16, tzinfo=UTC) + timedelta(days=number - 1, hours=6), "temp_c", float(number), seq=number)
    days = days_of(db, "pi", "uno-1", date(2026, 12, 1), "temp_c")
    # 12-08: the days 12-01..12-07 hold 1, 2, 3, 7 (4 values): not enough for a usual.
    assert days[("temp_c", date(2026, 12, 8))][2:] == (None, None)
    # 12-10: 12-01..12-09 hold 1, 2, 3, 7, 8, 9 = 6 values: still not enough.
    assert days[("temp_c", date(2026, 12, 10))][2:] == (None, None)
    # 12-11: 1, 2, 3, 7, 8, 9, 10 = 7 values: the median is 7, and the day's own 11 is left out.
    assert days[("temp_c", date(2026, 12, 11))][2:] == (7.0, 4.0)
    # 12-20: the previous 14 days are 12-06..12-19, holding 7..19 (13 values): the median is 13.
    assert days[("temp_c", date(2026, 12, 20))][2] == statistics.median(range(7, 20))
    assert days[("temp_c", date(2026, 12, 20))][2] == 13.0
    # 12-17 pins the length of the stretch: 12-03..12-16 hold 3 and 7..16 (11 values, median 11). A 13-day stretch would
    # give 11.5 and a 15-day one 10.5.
    assert days[("temp_c", date(2026, 12, 17))][2] == 11.0


def test_the_first_day_returned_has_its_own_usual_from_before_the_start(db: psycopg.Connection):
    for number in range(1, 16):
        put_pi(db, "uno-1", datetime(2026, 11, 30, 16, tzinfo=UTC) + timedelta(days=number - 1, hours=6), "temp_c", float(number), seq=number)
    days = days_of(db, "pi", "uno-1", date(2026, 12, 15), "temp_c")
    assert set(days) == {("temp_c", date(2026, 12, 15))}
    assert days[("temp_c", date(2026, 12, 15))][2] == 7.5  # days 1..14, read from before the 12-15 start


def test_steps_are_summed_per_day_and_other_samples_averaged(db: psycopg.Connection, wearable_db: psycopg.Connection):
    link(wearable_db, "u1", "p-1", START)
    noon = datetime(2026, 12, 2, 4, tzinfo=UTC)  # 12:00 local
    for minutes, steps in ((0, 100), (15, 150)):
        put_watch(wearable_db, "u1", "steps", noon + timedelta(minutes=minutes), steps, span=900)
    for minutes, hr in ((0, 60), (1, 80)):
        put_watch(wearable_db, "u1", "hr_bpm", noon + timedelta(minutes=minutes), hr)
    days = days_of(db, "watch", "p-1", date(2026, 12, 2))
    assert days[("steps", date(2026, 12, 2))][:2] == (250, 2)
    assert days[("hr_bpm", date(2026, 12, 2))][:2] == (70, 2)


def test_rhr_delta_averages_a_days_samples_before_it_takes_the_usual(db: psycopg.Connection, wearable_db: psycopg.Connection):
    """Two resting heart rates on one Taipei day (a watch that changed time zone) are one day, not two of the seven."""
    link(wearable_db, "u1", "p-1", START - timedelta(days=30))
    for number in range(7):  # seven days of 55, then an eighth day with two samples, 60 and 70
        put_watch(wearable_db, "u1", "rhr_bpm", datetime(2026, 11, 20, 16, tzinfo=UTC) + timedelta(days=number), 55.0, span=86400)
    eighth = datetime(2026, 11, 20, 16, tzinfo=UTC) + timedelta(days=7)
    put_watch(wearable_db, "u1", "rhr_bpm", eighth, 60.0, span=86400)
    put_watch(wearable_db, "u1", "rhr_bpm", eighth + timedelta(hours=5), 70.0, span=86400)
    rows = db.execute("SELECT at, value FROM insight_series WHERE metric_id = 'rhr_delta'").fetchall()
    assert rows == [(eighth, 10.0)]  # the day's 65 minus the usual 55, placed at the day's local midnight


def test_rhr_delta_is_the_rhr_row_s_delta_from_insight_day(db: psycopg.Connection, wearable_db: psycopg.Connection):
    link(wearable_db, "u1", "p-1", START - timedelta(days=30))
    for number in range(20):
        at = datetime(2026, 11, 20, 16, tzinfo=UTC) + timedelta(days=number)
        put_watch(wearable_db, "u1", "rhr_bpm", at, 55.0 + (number * 7) % 5, span=86400)
    every_metric = days_of(db, "watch", "p-1", date(2026, 11, 21))
    assert {metric for metric, _ in every_metric} == {"rhr_bpm"}  # `rhr_delta` is a column of that row, not a row
    days = {key: values for key, values in every_metric.items() if key[0] == "rhr_bpm"}
    deltas = {insight_day: values[3] for (_, insight_day), values in days.items() if values[3] is not None}
    from_series = {
        row[0].astimezone(UTC).date() + timedelta(days=1): row[1]
        for row in db.execute("SELECT at, value FROM insight_series WHERE metric_id = 'rhr_delta' ORDER BY at").fetchall()
    }
    assert deltas and deltas == pytest.approx(from_series)


@pytest.fixture(scope="module")
def reader() -> Iterator[psycopg.Connection]:
    """A migrated store holding the synthetic study, open as the dashboard role."""
    with pytest.MonkeyPatch.context() as patch:
        telemetry, control = scratch_database("insight_r", None), scratch_database("insight_rc", CONTROL_MIGRATIONS)
        urls = (next(telemetry), next(control))
        patch.setenv("TELEHEALTH_READER_PASSWORD", PASSWORD)
        connection = None
        try:
            assert main(["--database-url", urls[0], "--control-database-url", urls[1], "migrate"]) == 0
            with psycopg.connect(urls[0], autocommit=True) as app:
                seed_demo(app, days=10)
                # A watch value from before the participant's period: it belongs to nobody.
                app.execute(
                    "INSERT INTO wearable_sample (source, source_user_id, metric_id, sample_at, value, quality, summary_type,"
                    " summary_start, summary_variant) VALUES ('garmin', 'demo-u1', 'hr_bpm', now() - interval '40 days', 99,"
                    " 'valid', 'dailies', now() - interval '40 days', '')"
                )
                # Also before the period: a resting heart rate, and a 5 hour night with a score of 50.
                app.execute(
                    "INSERT INTO wearable_sample (source, source_user_id, metric_id, sample_at, value, quality, span_s, summary_type,"
                    " summary_start, summary_variant) VALUES ('garmin', 'demo-u1', 'rhr_bpm', now() - interval '40 days', 99,"
                    " 'valid', 86400, 'dailies', now() - interval '40 days', '')"
                )
                app.execute(
                    "INSERT INTO wearable_summary VALUES ('garmin', 'demo-u1', 'sleeps', now() - interval '40 days', '', 18000,"
                    " current_date - 40, %s, 'd', now())",
                    (json.dumps({"overallSleepScore": {"value": 50}}),),
                )
                # A participant with a period and no sample: a condition pushed below the attribution would meet this row.
                app.execute("INSERT INTO wearable_link VALUES ('garmin', 'demo-u5', 'demo5', 'dep-5', now() - interval '60 days', NULL)")
            connection = psycopg.connect(make_conninfo(urls[0], user=READER_ROLE, password=PASSWORD), autocommit=True)
            yield connection
        finally:
            if connection is not None:
                connection.close()
            for generator in (telemetry, control):
                next(generator, None)


def test_the_dashboard_role_reads_the_series_and_the_day_function_but_no_wearable_table(reader: psycopg.Connection):
    assert {row[0] for row in reader.execute("SELECT DISTINCT subject_id FROM insight_series WHERE source = 'pi'").fetchall()} == set(UNOS)
    assert {row[0] for row in reader.execute("SELECT DISTINCT subject_id FROM insight_series WHERE source = 'watch'").fetchall()} == set(PARTICIPANTS)
    assert reader.execute("SELECT count(*) FROM insight_day('watch', ARRAY['demo-a'], insight_today() - 3)").fetchone()[0] > 0
    assert reader.execute("SELECT count(*) FROM insight_day('pi', ARRAY['demo-uno-1'], insight_today() - 3)").fetchone()[0] > 0
    assert reader.execute("SELECT count(*) FROM insight_metric").fetchone()[0] > 0
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        reader.execute("SELECT * FROM wearable_link")


def test_a_condition_of_the_readers_own_does_not_run_on_a_value_that_belongs_to_nobody(reader: psycopg.Connection):
    """The 99 bpm before the period is unattributed. A caller's condition that divides by (99 - value) would raise if it
    ran on that row before attribution; through the series and the day function it must not."""
    assert reader.execute("SELECT count(*) FROM insight_series WHERE metric_id = 'hr_bpm' AND 1 / (99 - value) > 0").fetchone()[0] > 0
    assert reader.execute("SELECT count(*) FROM insight_series WHERE metric_id = 'hr_bpm' AND value = 99").fetchone() == (0,)
    assert reader.execute("SELECT count(*) FROM insight_day('watch', ARRAY['demo-a'], insight_today() - 40) WHERE value = 99").fetchone() == (0,)


def test_a_condition_of_the_readers_own_does_not_reach_the_nights_the_rhr_or_the_link_rows_either(reader: psycopg.Connection):
    """The 5 hour night with score 50, the 99 bpm resting rate and the link of a participant with no samples all belong
    to nobody or to nobody's data. A condition dividing by (value - theirs) raises if it runs on them."""
    for sql in (
        "SELECT count(*) FROM insight_sleep WHERE 1 / (sleep_h - 5) > 0",
        "SELECT count(*) FROM insight_series WHERE metric_id = 'sleep_h' AND 1 / (value - 5) > 0",
        "SELECT count(*) FROM insight_series WHERE metric_id = 'sleep_score' AND 1 / (value - 50) > 0",
        "SELECT count(*) FROM insight_series WHERE metric_id = 'rhr_bpm' AND 1 / (99 - value) > 0",
        "SELECT count(*) FROM insight_series WHERE metric_id = 'rhr_delta' AND 1 / (length(subject_id) - 5) > 0",
        "SELECT count(*) FROM insight_series WHERE source = 'watch' AND 1 / (length(subject_id) - 5) > 0",
    ):
        assert reader.execute(sql).fetchone()[0] > 0, sql


def test_every_view_the_role_reads_over_a_wearable_base_table_is_a_security_barrier_unless_it_shows_no_person(reader: psycopg.Connection):
    """The insight views are plain views because the views below them are barriers: if one stopped being (a later
    `CREATE OR REPLACE VIEW` that forgets the option), every view above it would leak."""
    rows = reader.execute(
        r"""
        SELECT v.relname FROM pg_class v
          JOIN pg_rewrite r ON r.ev_class = v.oid
          JOIN pg_depend d ON d.classid = 'pg_rewrite'::regclass AND d.objid = r.oid AND d.refclassid = 'pg_class'::regclass
          JOIN pg_class t ON t.oid = d.refobjid AND t.relkind IN ('r', 'p') AND t.relname LIKE 'wearable\_%'
         WHERE v.relkind = 'v' AND has_table_privilege(current_user, v.oid, 'SELECT')
           AND NOT coalesce('security_barrier=true' = ANY (v.reloptions), false)
         GROUP BY v.relname
        """
    ).fetchall()
    assert {row[0] for row in rows} == {"wearable_summary_status", "wearable_loader_status", "wearable_conflict_review"}


def test_the_demo_seeder_refuses_a_connection_to_another_machine_and_a_database_that_holds_rows(db: psycopg.Connection, wearable_db: psycopg.Connection):
    other = SimpleNamespace(info=SimpleNamespace(host="db.example.com", hostaddr=""))
    with pytest.raises(SystemExit):
        require_local_connection(other)
    # `host` says localhost but PGHOSTADDR sent the connection elsewhere.
    with pytest.raises(SystemExit):
        require_local_connection(SimpleNamespace(info=SimpleNamespace(host="localhost", hostaddr="10.0.0.5")))
    require_empty(db)
    put_pi(db, "uno-1", START, "temp_c", 24.0)
    with pytest.raises(SystemExit, match="telemetry_point"):
        require_empty(db)
    db.execute("TRUNCATE telemetry_point")
    link(wearable_db, "u1", "p-1", START)
    with pytest.raises(SystemExit, match="wearable_link"):
        require_empty(db)


@pytest.mark.parametrize("url", [
    "postgresql://u:p@localhost:5432/db",
    "postgresql://u:p@127.0.0.1/db",
    "postgresql://u:p@/db?host=/var/run/postgresql",
])
def test_the_demo_seeder_writes_only_to_this_machine(url: str):
    _check_local(url)


@pytest.mark.parametrize("url", [
    "postgresql://u:p@db.example.com/db",
    "postgresql://u:p@localhost/db?host=db.example.com",  # libpq lets the query parameter win over the address
    "postgresql://u:p@localhost/db?hostaddr=10.0.0.5",
    "postgresql://u:p@localhost,db.example.com/db",
    "postgresql:///db",  # no host: libpq would read PGHOST
])
def test_the_demo_seeder_refuses_any_other_host(url: str):
    with pytest.raises(SystemExit):
        _check_local(url)


def test_a_pi_day_is_one_row_that_gives_the_same_mean_sum_and_count_as_its_samples(db: psycopg.Connection):
    noon = datetime(2026, 12, 10, 4, tzinfo=UTC)  # 12:00 local
    for number, value in enumerate((10.0, 20.0, None)):
        put_pi(db, "uno-1", noon + timedelta(minutes=number), "temp_c", value, seq=number)
    put_pi(db, "uno-1", noon, "temp_c", 99.0, seq=9, quality="invalid")
    days = days_of(db, "pi", "uno-1", date(2026, 12, 10), "temp_c")
    assert days[("temp_c", date(2026, 12, 10))][:2] == (15.0, 3)  # the mean skips the null, `n` counts the sample
    assert db.execute("SELECT count(*) FROM insight_pi_day").fetchone() == (1,)


def test_a_refresh_replaces_the_days_it_covers_and_leaves_older_days_alone(db: psycopg.Connection):
    today = db.execute("SELECT insight_today()").fetchone()[0]
    old, recent = today - timedelta(days=20), today
    for day, seq in ((old, 1), (recent, 2)):
        put_pi(db, "uno-1", datetime.combine(day, datetime.min.time(), tzinfo=UTC) + timedelta(hours=4), "temp_c", 10.0, seq=seq)
    db.execute("CALL insight_refresh_pi_day(0, '{\"days\": 30}')")
    db.execute("DELETE FROM telemetry_point")  # retention drops the samples; a day already summarised stays
    put_pi(db, "uno-1", datetime.combine(recent, datetime.min.time(), tzinfo=UTC) + timedelta(hours=4), "temp_c", 30.0, seq=3)
    db.execute("CALL insight_refresh_pi_day(0, '{\"days\": 2}')")
    rows = db.execute("SELECT day, value_sum, n FROM insight_pi_day ORDER BY day").fetchall()
    assert rows == [(old, 10.0, 1), (recent, 30.0, 1)]


def test_five_minute_buckets_hold_each_sample_once_and_sum_to_the_day(db: psycopg.Connection):
    start = datetime(2026, 12, 10, 4, tzinfo=UTC)  # 12:00 local
    for number, (minutes, value) in enumerate(((1, 10.0), (4, 20.0), (5, 40.0))):
        put_pi(db, "uno-1", start + timedelta(minutes=minutes), "temp_c", value, seq=number)
    days_of(db, "pi", "uno-1", date(2026, 12, 10))
    assert db.execute("SELECT bucket, value_sum, value_n, n FROM insight_pi_5m ORDER BY bucket").fetchall() == [
        (start, 30.0, 2, 2),
        (start + timedelta(minutes=5), 40.0, 1, 1),
    ]
    assert db.execute("SELECT value_sum, value_n, n FROM insight_pi_day").fetchall() == [(70.0, 3, 3)]
