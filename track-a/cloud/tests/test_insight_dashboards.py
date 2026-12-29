"""The free comparison and the daily context dashboards: what their statements return for rows placed by hand, and
that what they say about themselves (links, presets, the home page) is true.

The statements are the ones in the dashboard files, run as the read-only role with Grafana's macros filled in by hand
(`dashboard_support.as_postgres`), so a column renamed in a query but not in a link fails here, not on a screen."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from urllib.parse import parse_qs, unquote

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from telehealth_cloud.cli import main
from telehealth_cloud.db import CONTROL_MIGRATIONS, READER_ROLE

from .conftest import scratch_database
from .dashboard_support import GRAFANA_DIR, as_postgres, load, panels, queries
from .insight_demo import PARTICIPANTS, UNOS, seed_demo
from .insight_rows import link, put_pi, put_sleep, put_watch

PASSWORD = "insight-dash-pw"
COMPARE = load(GRAFANA_DIR / "dashboards" / "compare.json")
INSIGHT = load(GRAFANA_DIR / "dashboards" / "insight.json")
WINDOW = ("2026-12-11T00:00:00Z", "2026-12-12T00:00:00Z")
HOUR_MS = 3_600_000
SIX_AM = datetime(2026, 12, 11, 6, tzinfo=UTC)
OVERLAY, SUMMARY, SIDE_BY_SIDE = 1, 2, 3
# What a matrix row's link asks the comparison to show: the matrices a whole day, the night table from 18:00 the evening
# before to 12:00 on the day the night ends.
SPAN_MS = {4: 86_399_999, 5: 86_399_999, 6: 18 * 3_600_000}
# What the two dashboards may read: the insight views and function, and the few relations a variable or an annotation
# needs (`latest_metric` and `device_event` are base tables the role already reads for every other dashboard), and the
# attributed forecast distributions the daily context page draws. No wearable base table, no registry.
ALLOWED_RELATIONS = {
    "insight_series", "insight_series_5m", "insight_metric", "insight_sleep", "insight_day",
    "wearable_sample_attributed", "wearable_summary_attributed", "risk_distribution_attributed", "latest_metric", "device_event",
}


def panel_sql(document: dict, panel_id: int) -> str:
    """The panel's first statement; the panels of a collapsed row are found too."""
    (panel,) = [p for p in panels(document) if p["id"] == panel_id]
    return panel["targets"][0]["rawSql"]


class Store:
    """A migrated store: `owner` places rows, `reader` is the role the dashboards connect as."""

    def __init__(self, owner: psycopg.Connection, reader: psycopg.Connection) -> None:
        self.owner, self.reader = owner, reader

    def run(self, document: dict, panel_id: int, window: tuple[str, str] | None = WINDOW, **values) -> tuple[list[str], list[tuple]]:
        cursor = self.reader.execute(as_postgres(panel_sql(document, panel_id), window, interval_ms=HOUR_MS, **values))
        return [column.name for column in cursor.description], cursor.fetchall()


def open_store(prefix: str, populate) -> Iterator[Store]:
    with pytest.MonkeyPatch.context() as patch:
        telemetry, control = scratch_database(prefix, None), scratch_database(prefix + "c", CONTROL_MIGRATIONS)
        urls = (next(telemetry), next(control))
        patch.setenv("TELEHEALTH_READER_PASSWORD", PASSWORD)
        owner = reader = None
        try:
            assert main(["--database-url", urls[0], "--control-database-url", urls[1], "migrate"]) == 0
            owner = psycopg.connect(urls[0], autocommit=True)
            populate(owner)
            reader = psycopg.connect(make_conninfo(urls[0], user=READER_ROLE, password=PASSWORD), autocommit=True)
            yield Store(owner, reader)
        finally:
            for connection in (reader, owner):
                if connection is not None:
                    connection.close()
            for generator in (telemetry, control):
                next(generator, None)


def place_by_hand(owner: psycopg.Connection) -> None:
    """One UNO and one participant with a value a day apart, so a shifted period lands on the other's time."""
    put_pi(owner, "uno-1", SIX_AM - timedelta(days=1), "temp_c", 20.0, seq=1)
    put_pi(owner, "uno-1", SIX_AM, "temp_c", 30.0, seq=2)
    put_pi(owner, "uno-1", SIX_AM, "rh_pct", 55.0, seq=3)
    link(owner, "u1", "p-1", datetime(2026, 11, 1, tzinfo=UTC))
    put_watch(owner, "u1", "resp_bpm", SIX_AM - timedelta(days=1), 14.0)
    put_watch(owner, "u1", "resp_bpm", SIX_AM, 16.0)
    put_sleep(owner, "u1", datetime(2026, 12, 10, 23, tzinfo=UTC), 8, date(2026, 12, 11), 80)  # overlaps the window
    put_sleep(owner, "u1", datetime(2026, 12, 13, 23, tzinfo=UTC), 8, date(2026, 12, 14), 80)  # after it
    # Three samples in the first bucket of 12-11 06:00 and one in the next: a mean of the two bucket means would give 40, not 25.
    for number, (minutes, value) in enumerate(((10, 10.0), (11, 10.0), (12, 10.0), (15, 70.0))):
        put_pi(owner, "uno-2", SIX_AM + timedelta(minutes=minutes), "temp_c", value, seq=10 + number)
    # Half an hour of a watch that reports every minute next to a Pi, whose samples become one row per five minutes.
    link(owner, "u3", "p-3", datetime(2026, 11, 1, tzinfo=UTC))
    for minute in range(30):
        put_watch(owner, "u3", "hr_bpm", SIX_AM + timedelta(minutes=minute), 60.0 + minute)
        put_pi(owner, "uno-3", SIX_AM + timedelta(minutes=minute), "dust_raw", 100.0 + minute, seq=20 + minute)
    owner.execute("CALL insight_refresh_pi_day(0, '{\"days\": 3650}')")  # the job's work, on the rows just placed


@pytest.fixture(scope="module")
def hand() -> Iterator[Store]:
    yield from open_store("insight_h", place_by_hand)


def seed_demo_with_a_high_resting_rate_today(owner: psycopg.Connection) -> None:
    """The synthetic study, except that demo-a's resting heart rate today is 70: far from the usual 56, so a usual that
    counted today would move."""
    seed_demo(owner, days=14)
    owner.execute(
        "UPDATE wearable_sample SET value = 70 WHERE source_user_id = 'demo-u1' AND metric_id = 'rhr_bpm'"
        " AND sample_at = (SELECT max(sample_at) FROM wearable_sample WHERE source_user_id = 'demo-u1' AND metric_id = 'rhr_bpm')"
    )


@pytest.fixture(scope="module")
def demo() -> Iterator[Store]:
    yield from open_store("insight_d", seed_demo_with_a_high_resting_rate_today)


def series_of(rows: list[tuple]) -> dict[str, list[tuple[datetime, float]]]:
    found = defaultdict(list)
    for at, name, value in rows:
        found[name].append((at, value))
    return dict(found)


def test_the_comparison_shifts_each_earlier_period_onto_the_window_and_keeps_the_axis_of_the_first_metric_left(hand: Store):
    _, rows = hand.run(COMPARE, OVERLAY, metric=("temp_c", "rh_pct"), uno=("uno-1",), participant=("p-1",), scale="raw", back="1")
    assert series_of(rows) == {
        "溫度 · uno-1": [(SIX_AM, 30.0)],
        "溫度 · uno-1 · 前1期": [(SIX_AM, 20.0)],  # yesterday's 20 degrees, drawn at today's 06:00
        "相對濕度 · uno-1（右軸）": [(SIX_AM, 55.0)],
    }


def test_standardising_and_the_relative_scale_use_one_scale_for_every_period(hand: Store):
    values = {}
    for scale in ("z", "ratio"):
        _, rows = hand.run(COMPARE, OVERLAY, metric=("temp_c",), uno=("uno-1",), participant=("p-1",), scale=scale, back="1")
        values[scale] = {name: found[0][1] for name, found in series_of(rows).items()}
    # 20 and 30 together: mean and median 25, sample standard deviation 7.07.
    assert values["z"] == pytest.approx({"溫度 · uno-1": 0.7071, "溫度 · uno-1 · 前1期": -0.7071}, abs=1e-3)
    assert values["ratio"] == pytest.approx({"溫度 · uno-1": 1.2, "溫度 · uno-1 · 前1期": 0.8})


def test_no_earlier_period_when_none_is_asked_for_and_only_the_selected_subjects_appear(hand: Store):
    _, rows = hand.run(COMPARE, OVERLAY, metric=("temp_c",), uno=("uno-1",), participant=("p-1",), scale="raw", back="0")
    assert set(series_of(rows)) == {"溫度 · uno-1"}
    # A watch metric with no participant selected, and a Pi metric with no UNO selected, draw nothing.
    _, rows = hand.run(COMPARE, OVERLAY, metric=("resp_bpm", "temp_c"), uno=("uno-9",), participant=("p-1",), scale="raw", back="0")
    assert set(series_of(rows)) == {"呼吸 · p-1"}
    _, rows = hand.run(COMPARE, OVERLAY, metric=("resp_bpm",), uno=("uno-1",), participant=("p-9",), scale="raw", back="0")
    assert rows == []


def test_a_pi_and_a_watch_in_different_deployments_are_drawn_together(hand: Store):
    """The hand-placed Pi reports under one deployment and the watch under another: nothing joins them."""
    _, rows = hand.run(COMPARE, OVERLAY, metric=("temp_c", "resp_bpm"), uno=("uno-1",), participant=("p-1",), scale="raw", back="0")
    assert set(series_of(rows)) == {"溫度 · uno-1", "呼吸 · p-1（右軸）"}


@pytest.mark.parametrize("panel_id", [OVERLAY, SIDE_BY_SIDE])
def test_a_watch_and_a_pi_have_a_value_in_the_same_buckets_at_the_finest_interval(panel_id: int, hand: Store):
    """Grafana joins the series of a chart on time: a bucket only the watch has is a null for the Pi, and a null between
    every two Pi values draws the Pi as unconnected dots."""
    (panel,) = [p for p in COMPARE["panels"] if p["id"] == panel_id]
    interval_ms = int(panel["interval"].removesuffix("m")) * 60_000
    sql = as_postgres(panel_sql(COMPARE, panel_id), WINDOW, interval_ms=interval_ms, metric=("hr_bpm", "dust_raw"),
                      uno=("uno-3",), participant=("p-3",), scale="z", back="0")
    watch, pi = ([at for at, _ in found] for _, found in sorted(series_of(hand.reader.execute(sql).fetchall()).items()))
    assert watch == pi == [SIX_AM + timedelta(minutes=5 * bucket) for bucket in range(6)]


def test_the_number_of_earlier_periods_is_clamped_whatever_the_address_bar_says(hand: Store):
    """`var-back` can be set from the URL; each earlier period multiplies the rows read, so the statements cap it at 7."""
    asked = {back: hand.run(COMPARE, panel, metric=("temp_c",), uno=("uno-1",), participant=("p-1",), scale="raw", back=back)[1]
             for panel in (OVERLAY, SIDE_BY_SIDE) for back in ("7", "100000000")}
    assert asked["100000000"] == asked["7"]
    assert hand.run(COMPARE, OVERLAY, metric=("temp_c",), uno=("uno-1",), participant=("p-1",), scale="raw", back="-5")[1] == hand.run(
        COMPARE, OVERLAY, metric=("temp_c",), uno=("uno-1",), participant=("p-1",), scale="raw", back="0")[1]


def test_periods_that_overlap_count_each_sample_once_in_the_scale(hand: Store):
    """Two days shown with a one-day period: the 12-10 value is in the window and again in the previous period, but the
    median it is measured against is that of the two samples, 25, not of the three readings, 20."""
    window = ("2026-12-10T00:00:00Z", "2026-12-12T00:00:00Z")
    _, rows = hand.run(COMPARE, OVERLAY, window, metric=("temp_c",), uno=("uno-1",), participant=("p-1",), scale="ratio", back="1")
    found = series_of(rows)
    assert found["溫度 · uno-1"] == [(SIX_AM - timedelta(days=1), 0.8), (SIX_AM, 1.2)]
    assert found["溫度 · uno-1 · 前1期"] == [(SIX_AM, 0.8)]


def test_the_side_by_side_panel_draws_one_metric_without_an_axis_marker(hand: Store):
    _, rows = hand.run(COMPARE, SIDE_BY_SIDE, metric="temp_c", uno=("uno-1",), participant=("p-1",), scale="raw", back="1")
    assert set(series_of(rows)) == {"溫度 · uno-1", "溫度 · uno-1 · 前1期"}


def test_the_summary_gives_both_periods_the_difference_and_how_much_of_the_window_has_a_value(hand: Store):
    columns, rows = hand.run(COMPARE, SUMMARY, metric=("temp_c",), uno=("uno-1",), participant=("p-1",), back="1")
    assert columns == ["對象", "指標", "單位", "本期", "前期", "差", "差 %", "樣本數", "覆蓋率 %"]
    ((subject, metric, unit, current, previous, difference, percent, samples, coverage),) = rows
    assert (subject, metric, unit, current, previous, difference, percent, samples) == ("uno-1", "溫度", "°C", 30.0, 20.0, 10.0, 50.0, 1)
    assert float(coverage) == pytest.approx(100 / 288)  # one 5-minute bucket of the 288 in a day


def test_the_sleep_annotation_returns_the_nights_that_overlap_the_window_as_regions(hand: Store):
    (annotation,) = [a for a in COMPARE["annotations"]["list"] if a["name"] == "睡眠"]
    cursor = hand.reader.execute(as_postgres(annotation["target"]["rawSql"], WINDOW, participant=("p-1",)))
    ((start, end, text, tags),) = cursor.fetchall()
    assert (start, end, tags) == (datetime(2026, 12, 10, 23, tzinfo=UTC), datetime(2026, 12, 11, 7, tzinfo=UTC), "sleep")
    assert "p-1" in text


@pytest.mark.parametrize("document", [COMPARE, INSIGHT], ids=["compare", "insight"])
def test_the_dashboards_read_only_views_and_never_pair_a_person_with_a_pi_by_deployment(document: dict, hand: Store):
    relations = {row[0] for row in hand.reader.execute(
        "SELECT relname FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relkind IN ('r', 'v', 'p')").fetchall()}
    for where, _datasource, sql in queries(document):
        assert not (set(re.findall(r"[a-z_]+", sql)) & relations) - ALLOWED_RELATIONS, where
        assert "deployment" not in sql, where


@pytest.mark.parametrize("document", [COMPARE, INSIGHT], ids=["compare", "insight"])
def test_a_template_variable_reaches_the_statement_only_as_a_quoted_string(document: dict):
    """A dashboard's variables can be set from the address bar, so none may be written into SQL as bare text."""
    for where, _datasource, sql in queries(document):
        for name, form in re.findall(r"\$\{(\w+)(?::(\w+))?\}", sql):
            assert form == "sqlstring" or name == "__interval_ms", (where, name)


def test_every_statement_runs_and_the_variables_list_what_the_store_holds(demo: Store):
    for document in (COMPARE, INSIGHT):
        for _where, _datasource, sql in queries(document):
            demo.reader.execute(as_postgres(sql, None, uno=UNOS, participant=PARTICIPANTS, metric=("temp_c", "hr_bpm"))).fetchall()
    variables = {v["name"]: v for v in COMPARE["templating"]["list"]}
    uno = demo.reader.execute(variables["uno"]["query"]["rawSql"]).fetchall()
    participant = demo.reader.execute(variables["participant"]["query"]["rawSql"]).fetchall()
    metric = demo.reader.execute(variables["metric"]["query"]["rawSql"]).fetchall()
    assert [row[0] for row in uno] == list(UNOS) and [row[0] for row in participant] == list(PARTICIPANTS)
    assert {row[0] for row in metric} == {row[0] for row in demo.reader.execute("SELECT metric_id FROM insight_metric")}
    assert all(row[1] for row in metric)


def test_a_preset_names_metrics_and_scales_that_exist_and_dashboards_that_are_provisioned(demo: Store):
    metrics = {row[0] for row in demo.reader.execute("SELECT metric_id FROM insight_metric").fetchall()}
    uids = {load(path)["uid"] for path in (GRAFANA_DIR / "dashboards").glob("*.json")}
    presets = 0
    for entry in COMPARE["links"]:
        path, _, query = entry["url"].partition("?")
        assert path.removeprefix("/d/") in uids, entry["title"]
        parameters = parse_qs(query)
        for metric in parameters.get("var-metric", []):
            assert metric in metrics, (entry["title"], metric)
            presets += 1
        for scale in parameters.get("var-scale", []):
            assert scale in {"raw", "z", "ratio"}, entry["title"]
        for period in parameters.get("var-period", []):
            demo.reader.execute("SELECT %s::interval", (unquote(period),))
    assert presets >= 6  # the presets carry their metrics in the link; the other two carry the current choice


def test_the_home_cards_compare_today_with_the_previous_fourteen_days(demo: Store):
    columns, rows = demo.run(INSIGHT, 1, None, participant="demo-a")
    assert columns == ["指標", "今天", "平常", "差", "差 %"]
    rhr = {row[0]: row for row in rows}["靜息心率（bpm）"]
    # demo-a's resting heart rate is 55 + (day number % 3) on the 13 earlier days (median 56) and 70 today.
    assert rhr[1:4] == (70.0, 56.0, 14.0)
    _, pi_rows = demo.run(INSIGHT, 2, None, uno="demo-uno-1")
    assert {row[0] for row in pi_rows} >= {"溫度（°C）", "光線（ADC）"}


def test_a_matrix_row_links_to_that_day_and_every_field_the_link_uses_is_a_column(demo: Store):
    for panel in panels(INSIGHT):
        links = panel.get("fieldConfig", {}).get("defaults", {}).get("links")
        if not links:
            continue
        columns, rows = demo.run(INSIGHT, panel["id"], None, participant=PARTICIPANTS, uno=UNOS)
        assert rows, panel["title"]
        used = set(re.findall(r"\$\{__data\.fields\.(\w+)\}", links[0]["url"]))
        assert used <= set(columns), (panel["title"], used - set(columns))
        first = dict(zip(columns, rows[0], strict=True))
        assert first["to_ms"] - first["from_ms"] == SPAN_MS[panel["id"]], panel["title"]


def test_the_environment_of_a_night_and_of_the_day_come_from_that_participants_sleep_and_the_chosen_uno(demo: Store):
    columns, rows = demo.run(INSIGHT, 6, None, participant=("demo-a",), uno=("demo-uno-1",))
    row = dict(zip(columns, rows[1], strict=True))  # the second newest night: its day has ended, so it has a day's samples
    (night,) = demo.reader.execute(
        "SELECT sleep_start, sleep_end, day FROM insight_sleep WHERE participant_id = 'demo-a' AND day = %s::date", (row["night"],)
    ).fetchall()
    expected = demo.reader.execute(
        "SELECT avg(value) FILTER (WHERE at >= %s AND at < %s),"
        "       avg(value) FILTER (WHERE at >= timezone('Asia/Taipei', (%s::date + interval '8 hours')::timestamp)"
        "                            AND at < timezone('Asia/Taipei', (%s::date + interval '20 hours')::timestamp))"
        "  FROM insight_series WHERE source = 'pi' AND subject_id = 'demo-uno-1' AND metric_id = 'temp_c'",
        (night[0], night[1], night[2], night[2]),
    ).fetchone()
    assert (row["sleep_temp"], row["day_temp"]) == pytest.approx(expected)
    assert row["sleep_temp"] != pytest.approx(row["day_temp"])  # the two windows are different stretches of the day


def test_the_image_opens_on_the_daily_context_dashboard():
    dockerfile = (GRAFANA_DIR / "Dockerfile").read_text(encoding="utf-8")
    assert "GF_DASHBOARDS_DEFAULT_HOME_DASHBOARD_PATH=/etc/grafana/dashboards/insight.json" in dockerfile
    assert INSIGHT["uid"] == "telehealth-insight" and COMPARE["uid"] == "telehealth-compare"


def test_a_mean_over_buckets_weighs_each_bucket_by_its_samples_and_the_count_is_the_samples(hand: Store):
    _, rows = hand.run(COMPARE, SUMMARY, metric=("temp_c",), uno=("uno-2",), participant=("p-1",), back="0")
    ((_, _, _, current, _, _, _, samples, coverage),) = rows
    assert (current, samples) == (pytest.approx(25.0), 4)  # (10 + 10 + 10 + 70) / 4
    assert float(coverage) == pytest.approx(200 / 288)  # two buckets of the day
