"""The panels that read a five-minute rollup beyond six hours give the numbers the samples give, and the ingest
dashboard separates one UNO from another. Run as the owner of a freshly migrated store (the privileges the role needs are
checked by `test_dashboards.py`)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import psycopg
import pytest

from .dashboard_support import GRAFANA_DIR, as_postgres, load

START = datetime(2026, 12, 10, 4, tzinfo=UTC)  # on a five-minute boundary
METRICS = ("temp_c", "rh_pct", "light_raw", "dust_raw", "co_raw", "sound_raw")
SHORT_WINDOW = ((START - timedelta(hours=1)).isoformat(), (START + timedelta(hours=2)).isoformat())
LONG_WINDOW = ((START - timedelta(hours=1)).isoformat(), (START + timedelta(hours=8)).isoformat())
CHANGED = {"metrics": 6, "device": 3, "fleet": 5}  # dashboards and how many of their panels have a rollup branch
VARIABLES = {
    "deployment": "dep-pi", "device": "uno-1", "time_basis": "edge_received", "metric": "temp_c", "uno": ("uno-1", "uno-2"),
}


def put_sample(conn: psycopg.Connection, device: str, at: datetime, seq: int, *, quality: str = "valid", basis: str = "edge_received",
               uptime_ms: int = 0, value: float = 20.0) -> None:
    """One sample with all six metrics, so a sample count taken from any metric is the same."""
    for number, metric in enumerate(METRICS):
        conn.execute(
            "INSERT INTO telemetry_point (device_id, deployment_id, time_basis, timeline_at, stream_id, seq, metric_id, value,"
            " quality, edge_received_at, received_at, uptime_ms, context_id, batch_id)"
            " VALUES (%s, 'dep-pi', %s, %s, 's1', %s, %s, %s, %s, %s, %s, %s, 1, 'b')",
            (device, basis, at, seq, metric, None if quality == "missing" else value + number, quality, at, at, uptime_ms),
        )


@pytest.fixture
def samples(db: psycopg.Connection) -> psycopg.Connection:
    """Two UNOs, three buckets, valid, invalid and missing readings, both time bases; every sample of a bucket at its start."""
    seq = 0
    for device, base in (("uno-1", 10.0), ("uno-2", 50.0)):
        for bucket, quality in enumerate(("valid", "valid", "invalid")):
            at = START + timedelta(minutes=5 * bucket)
            for repeat in range(3):
                put_sample(db, device, at, seq, quality=quality if repeat < 2 else "missing", uptime_ms=60_000 * (bucket + 1) + repeat,
                           value=base + 10 * bucket + repeat)
                seq += 1
    put_sample(db, "uno-1", START, seq, basis="cloud_received")
    db.execute("CALL insight_refresh_pi_day(0, '{\"days\": 3650}')")
    return db


def panel_sql(dashboard: str) -> list[tuple[str, str]]:
    document = load(GRAFANA_DIR / "dashboards" / f"{dashboard}.json")
    return [(p["title"], p["targets"][0]["rawSql"]) for p in document["panels"] if "telemetry_5m" in p.get("targets", [{}])[0].get("rawSql", "")]


def run(conn: psycopg.Connection, sql: str, window: tuple[str, str]) -> list[tuple]:
    rows = conn.execute(as_postgres(sql, window, **VARIABLES)).fetchall()
    return sorted((tuple(round(float(v), 9) if isinstance(v, float | Decimal) else v for v in row) for row in rows), key=repr)


@pytest.mark.parametrize("dashboard", CHANGED)
def test_each_changed_panel_has_the_same_answer_from_the_samples_and_from_the_rollup(dashboard: str, samples: psycopg.Connection):
    panels = panel_sql(dashboard)
    assert len(panels) == CHANGED[dashboard], [title for title, _ in panels]
    for title, sql in panels:
        raw = run(samples, sql, SHORT_WINDOW)  # three hours: the samples
        rolled = run(samples, sql, LONG_WINDOW)  # eight hours: the rollup
        assert raw, title
        assert raw == rolled, title


def test_the_rollup_answers_from_its_own_table_beyond_six_hours_and_from_the_samples_within(samples: psycopg.Connection):
    # A rollup row that disagrees with the samples shows which table each range reads.
    samples.execute("UPDATE telemetry_5m SET value_sum = value_sum + 1000 WHERE device_id = 'uno-1' AND metric_id = 'temp_c'")
    (_, sql), = [p for p in panel_sql("metrics") if "temp_c" in p[1]]
    within, beyond = run(samples, sql, SHORT_WINDOW), run(samples, sql, LONG_WINDOW)
    assert within != beyond
    assert max(v for _, v in beyond) > 100 > max(v for _, v in within)


def min_interval_variable(dashboard: str) -> dict:
    (variable,) = [v for v in load(GRAFANA_DIR / "dashboards" / f"{dashboard}.json")["templating"]["list"] if v["name"] == "min_interval"]
    return variable


@pytest.mark.parametrize("dashboard", CHANGED)
def test_the_rollup_charts_never_bucket_finer_than_the_rollup(dashboard: str, samples: psycopg.Connection):
    """Grafana fills every empty bucket of a chart with a gap, so a five-minute rollup grouped by a finer `$__interval`
    is drawn as unconnected dots. The minimum interval of each chart that reads the rollup follows the range: five
    minutes when the rollup is read, five seconds when the samples are."""
    document = load(GRAFANA_DIR / "dashboards" / f"{dashboard}.json")
    series = [p for p in document["panels"] if p["type"] == "timeseries" and "telemetry_5m" in p["targets"][0]["rawSql"]]
    assert series and all(p["interval"] == "${min_interval}" for p in series), [p["title"] for p in series]
    sql = min_interval_variable(dashboard)["query"]["rawSql"]
    assert samples.execute(as_postgres(sql, SHORT_WINDOW)).fetchall() == [("5s",)]
    assert samples.execute(as_postgres(sql, LONG_WINDOW)).fetchall() == [("5m",)]
    assert min_interval_variable(dashboard)["refresh"] == 2  # re-read when the range changes


def test_the_ingest_charts_bucket_no_finer_than_the_batches_arrive():
    """One ingest_batch row arrives per Pi batch (every minute by default); a finer bucket leaves empty ones between them."""
    document = load(GRAFANA_DIR / "dashboards" / "database.json")
    charts = [p for p in document["panels"] if p["type"] == "timeseries" and "ingest_batch" in p["targets"][0]["rawSql"]]
    assert len(charts) == 2 and all(p["interval"] == "5m" for p in charts), [p["title"] for p in charts]


def test_five_minute_rows_keep_quality_basis_and_the_largest_uptime(samples: psycopg.Connection):
    rows = samples.execute(
        "SELECT time_basis, quality, n, value_n, value_min, value_max, uptime_max_ms FROM telemetry_5m"
        " WHERE device_id = 'uno-1' AND metric_id = 'temp_c' ORDER BY bucket, time_basis, quality"
    ).fetchall()
    assert rows == [
        ("cloud_received", "valid", 1, 1, 20.0, 20.0, 0),
        ("edge_received", "missing", 1, 0, None, None, 60_002),
        ("edge_received", "valid", 2, 2, 10.0, 11.0, 60_001),
        ("edge_received", "missing", 1, 0, None, None, 120_002),
        ("edge_received", "valid", 2, 2, 20.0, 21.0, 120_001),
        ("edge_received", "invalid", 2, 2, 30.0, 31.0, 180_001),
        ("edge_received", "missing", 1, 0, None, None, 180_002),
    ]


def ingest_panel(title: str) -> str:
    document = load(Path(GRAFANA_DIR / "dashboards" / "database.json"))
    (panel,) = [p for p in document["panels"] if p["title"] == title]
    return panel["targets"][0]["rawSql"]


@pytest.fixture
def ingest(db: psycopg.Connection) -> psycopg.Connection:
    rows = (
        ("uno-1", 10, 1, 4, 40.0, 30.0),
        ("uno-1", 10, 0, 4, 20.0, 10.0),
        ("uno-2", 30, 15, 0, 0.0, None),
    )
    for number, (device, points, invalid, latency_n, latency_sum, latency_max) in enumerate(rows):
        db.execute(
            "INSERT INTO ingest_batch VALUES (%s, %s, 'dep-pi', %s, %s, %s, %s, %s)",
            (START + timedelta(minutes=number), device, points, invalid, latency_n, latency_sum, latency_max),
        )
    return db


def ingest_rows(conn: psycopg.Connection, title: str, uno: tuple[str, ...]) -> list[tuple]:
    sql = ingest_panel(title)
    return conn.execute(as_postgres(sql, LONG_WINDOW, uno=uno)).fetchall()


def test_the_ingest_stats_follow_the_selected_unos(ingest: psycopg.Connection):
    both, first = ("uno-1", "uno-2"), ("uno-1",)
    assert ingest_rows(ingest, "區間內收件的點數", both) == [(50,)]
    assert ingest_rows(ingest, "區間內收件的點數", first) == [(20,)]
    assert ingest_rows(ingest, "區間內有收件的 UNO", both) == [(2,)]
    assert ingest_rows(ingest, "區間內有收件的 UNO", first) == [(1,)]
    assert ingest_rows(ingest, "無效與缺測的比例", both) == [(pytest.approx(16 / 50),)]
    assert ingest_rows(ingest, "無效與缺測的比例", first) == [(pytest.approx(1 / 20),)]


def test_the_ingest_charts_draw_one_series_per_uno(ingest: psycopg.Connection):
    both = ("uno-1", "uno-2")
    # the helper's one-minute buckets: each of the three batches is a bucket of its own
    points = ingest_rows(ingest, "每個時間桶收件的點數", both)
    assert sorted((metric, value) for _, metric, value in points) == [("uno-1", 10), ("uno-1", 10), ("uno-2", 30)]
    latency = {(metric, mean, maximum) for _, metric, mean, maximum in ingest_rows(ingest, "送達延遲（Pi 收到樣本到雲端收件）", both)}
    # uno-2's batch carried no Pi clock, so it has no mean and no maximum to plot
    assert latency == {("uno-1", 10.0, 30.0), ("uno-1", 5.0, 10.0), ("uno-2", None, None)}


def test_the_uno_table_counts_only_the_batches_of_the_range(ingest: psycopg.Connection):
    ingest.execute(
        "INSERT INTO latest_metric VALUES ('uno-1', 'dep-pi', 'temp_c', %s, 's1', 1, 20), ('uno-3', 'dep-pi', 'temp_c', %s, 's1', 1, 20)",
        (START, START),
    )
    columns_and_rows = ingest.execute(as_postgres(ingest_panel("各 UNO 收件狀況"), LONG_WINDOW))
    names = [c.name for c in columns_and_rows.description]
    table = {row[0]: dict(zip(names, row, strict=True)) for row in columns_and_rows.fetchall()}
    assert table["uno-1"]["區間內收件點數"] == 20 and table["uno-1"]["最後收件"] == START + timedelta(minutes=1)
    assert table["uno-2"]["區間內收件點數"] == 30 and table["uno-2"]["區間內非有效比例"] == 0.5
    assert table["uno-3"]["區間內收件點數"] == 0 and table["uno-3"]["最後收件"] is None  # known, but nothing came in this range
