"""Synthetic data for the insight views and dashboards: two UNOs and two watches, relative to now.

Nothing here is real. The ids (`demo-uno-1`, `demo-a`, ...) name no UNO and no participant, and the values are
smooth functions of the clock, so the same run always draws the same curves. Each watch sits in a deployment
of its own, and neither is the UNOs' deployment, on purpose: no view or dashboard may pair a person with a Pi by
`deployment_id`.

Tests call `seed_demo`. To look at the dashboards on a local Grafana, run it against a scratch database:

    python -m tests.insight_demo postgresql://postgres:pw@localhost:55432/scratch --days 14

It writes a pretend study into the database it is given, so it refuses any host that is not this machine and any
database that already holds telemetry or wearable data. `deploy/aws/tunnel.sh` also listens on localhost: never point
this at it."""

from __future__ import annotations

import argparse
import json
from dataclasses import dataclass
from datetime import datetime, timedelta

import psycopg
from psycopg.conninfo import conninfo_to_dict

UNOS = ("demo-uno-1", "demo-uno-2")
PARTICIPANTS = ("demo-a", "demo-b")
UNO_DEPLOYMENT = "install-demo"
WATCH_DEPLOYMENTS = {"demo-a": "install-demo-a", "demo-b": "install-demo-b"}
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}

# Each metric is a daily wave around a level, shifted per UNO so the two Pis are not the same curve. `sound_raw` also
# has a burst each night at 03:10 local time, the kind of event the comparison dashboard is for.
_PI_VALUE = """
  CASE m.metric_id
    WHEN 'temp_c'    THEN 24 + 3 * sin(2 * pi() * (d.h - 14) / 24) + d.shift
    WHEN 'rh_pct'    THEN 60 - 8 * sin(2 * pi() * (d.h - 14) / 24) - 2 * d.shift
    WHEN 'light_raw' THEN greatest(0, 500 * sin(2 * pi() * (d.h - 6) / 24)) + 20 * d.shift
    WHEN 'dust_raw'  THEN 100 + 15 * sin(2 * pi() * d.h / 12) + 10 * d.shift
    WHEN 'co_raw'    THEN 150 + 10 * sin(2 * pi() * d.h / 8) + 5 * d.shift
    WHEN 'sound_raw' THEN 40 + 6 * d.shift + CASE WHEN abs(d.h - 3.17) < 0.1 THEN 90 ELSE 0 END
  END"""


@dataclass(frozen=True)
class Demo:
    """What `seed_demo` wrote: the local day numbering the checks need."""

    today: object  # the local (Asia/Taipei) date the data runs up to
    first_day: object


def seed_demo(conn: psycopg.Connection, *, days: int = 14, pi_period_s: int = 300, watch_period_s: int = 300) -> Demo:
    """Writes `days` of data ending now, to an empty store (an autocommit connection)."""
    today = conn.execute("SELECT timezone('Asia/Taipei', now())::date").fetchone()[0]
    first_day = today - timedelta(days=days - 1)
    start = conn.execute("SELECT timezone('Asia/Taipei', %s::timestamp)", (first_day,)).fetchone()[0]
    _seed_pi(conn, start, pi_period_s)
    conn.execute("CALL insight_refresh_pi_day(0, %s)", (json.dumps({"days": days + 1}),))
    _seed_watch(conn, start, first_day, today, watch_period_s)
    return Demo(today, first_day)


def _seed_pi(conn: psycopg.Connection, start: datetime, period_s: int) -> None:
    for number, device in enumerate(UNOS):
        conn.execute(
            f"""
            INSERT INTO telemetry_point (device_id, deployment_id, time_basis, timeline_at, stream_id, seq, metric_id,
                                         value, quality, edge_received_at, received_at, uptime_ms, context_id, batch_id)
            SELECT %(device)s, %(deployment)s, 'edge_received', t, 's1', floor(extract(epoch FROM t) / %(period)s)::bigint,
                   m.metric_id, {_PI_VALUE}, 'valid', t, t, 0, 1, 'demo'
              FROM generate_series(%(start)s::timestamptz, now(), make_interval(secs => %(period)s)) AS t,
                   LATERAL (SELECT %(shift)s::double precision AS shift,
                                   extract(hour FROM timezone('Asia/Taipei', t)) + extract(minute FROM timezone('Asia/Taipei', t)) / 60.0 AS h) AS d,
                   (VALUES ('temp_c'), ('rh_pct'), ('light_raw'), ('dust_raw'), ('co_raw'), ('sound_raw')) AS m (metric_id)
            """,
            {"device": device, "deployment": UNO_DEPLOYMENT, "period": period_s, "start": start, "shift": number * 1.5},
        )
        conn.execute(
            """
            INSERT INTO latest_metric (device_id, deployment_id, metric_id, timeline_at, stream_id, seq, value)
            SELECT device_id, deployment_id, metric_id, max(timeline_at), 's1', max(seq), (array_agg(value ORDER BY timeline_at DESC))[1]
              FROM telemetry_point WHERE device_id = %s GROUP BY device_id, deployment_id, metric_id
            """,
            (device,),
        )
        conn.execute(
            "INSERT INTO device_event (device_id, deployment_id, event_id, event_type, stream_id, time_basis, timeline_at,"
            " observed_at, time_quality, detail, received_at, batch_id)"
            " VALUES (%s, %s, 'demo-usb', 'usb_detached', 's1', 'edge_received', now() - interval '3 hours', NULL, 'synced', '{}', now(), 'demo')",
            (device, UNO_DEPLOYMENT),
        )


def _seed_watch(conn: psycopg.Connection, start: datetime, first_day, today, period_s: int) -> None:
    for number, participant in enumerate(PARTICIPANTS):
        user = f"demo-u{number + 1}"
        conn.execute(
            "INSERT INTO wearable_link VALUES ('garmin', %s, %s, %s, %s, NULL)",
            (user, participant, WATCH_DEPLOYMENTS[participant], start - timedelta(days=1)),
        )
        conn.execute(
            """
            INSERT INTO wearable_sample (source, source_user_id, metric_id, sample_at, value, quality, summary_type,
                                         summary_start, summary_variant)
            SELECT 'garmin', %(user)s, m.metric_id,
                   t, CASE m.metric_id WHEN 'hr_bpm' THEN 68 + 12 * sin(2 * pi() * (d.h - 15) / 24) + %(shift)s
                                       ELSE 15 + 1.5 * sin(2 * pi() * (d.h - 15) / 24) + %(shift)s::double precision / 10 + CASE WHEN abs(d.h - 3.17) < 0.1 THEN 3 ELSE 0 END END,
                   'valid', 'dailies', date_trunc('day', t), ''
              FROM generate_series(%(start)s::timestamptz, now(), make_interval(secs => %(period)s)) AS t,
                   LATERAL (SELECT extract(hour FROM timezone('Asia/Taipei', t)) + extract(minute FROM timezone('Asia/Taipei', t)) / 60.0 AS h) AS d,
                   (VALUES ('hr_bpm'), ('resp_bpm')) AS m (metric_id)
            """,
            {"user": user, "period": period_s, "start": start, "shift": number * 4},
        )
        now = conn.execute("SELECT now()").fetchone()[0]
        day = first_day
        while day <= today:
            midnight = conn.execute("SELECT timezone('Asia/Taipei', %s::timestamp)", (day,)).fetchone()[0]
            rhr = 55 + number * 4 + (day - first_day).days % 3
            for metric, value, span in (("rhr_bpm", rhr, 86400), ("steps_day", 6000 + 500 * number + 100 * (day - first_day).days, 86400)):
                conn.execute(
                    "INSERT INTO wearable_sample (source, source_user_id, metric_id, sample_at, value, quality, span_s, summary_type,"
                    " summary_start, summary_variant) VALUES ('garmin', %s, %s, %s, %s, 'valid', %s, 'dailies', %s, '')",
                    (user, metric, midnight, value, span, midnight),
                )
            night = midnight - timedelta(hours=1)  # the night that ends on `day`, from 23:00 the evening before
            duration = 7 * 3600 + 1800 + 600 * number
            if night + timedelta(seconds=duration) > now:
                day += timedelta(days=1)
                continue  # tonight's sleep has not ended yet
            record = {"calendarDate": day.isoformat(), "overallSleepScore": {"value": 70 + number * 5 + (day - first_day).days % 4}}
            conn.execute(
                "INSERT INTO wearable_summary VALUES ('garmin', %s, 'sleeps', %s, '', %s, %s, %s, 'digest', %s)",
                (user, night, duration, day, json.dumps(record), night + timedelta(seconds=duration)),
            )
            day += timedelta(days=1)
        conn.execute(
            "INSERT INTO wearable_summary VALUES ('garmin', %s, 'moveIQActivities', now() - interval '5 hours', '', 1200,"
            " NULL, %s, 'digest', now())",
            (user, json.dumps({"activityType": "walking"})),
        )


SEEDED_TABLES = ("telemetry_point", "latest_metric", "device_event", "wearable_link", "wearable_sample", "wearable_summary")


def _is_local(host: str) -> bool:
    return host in LOCAL_HOSTS or host.startswith("/")


def _check_local(database_url: str) -> None:
    """Every host the connection string can reach, as libpq reads it (`host`, `hostaddr`, a `?host=` parameter), must be
    this machine, and one must be named: with none, libpq falls back to the environment's PGHOST."""
    info = conninfo_to_dict(database_url)
    hosts = [host for field in ("host", "hostaddr") for host in (info.get(field) or "").split(",") if host]
    if not hosts:
        raise SystemExit("name the host in the connection string (localhost or 127.0.0.1): the environment's PGHOST is not trusted")
    remote = [host for host in hosts if not _is_local(host)]
    if remote:
        raise SystemExit(f"refusing to write a synthetic study into {remote[0]!r}: only this machine is allowed")


def require_local_connection(conn: psycopg.Connection) -> None:
    """Checks the connection that is actually open: the host libpq used (a set PGHOSTADDR beats the string)."""
    used = [host for host in (conn.info.host, conn.info.hostaddr) if host]
    if not used or not all(_is_local(host) for host in used):
        raise SystemExit(f"refusing to write a synthetic study into {used}: only this machine is allowed")


def require_empty(conn: psycopg.Connection) -> None:
    """No table the seeder writes holds a row, so a real study (or a tunnel to one) is never written into."""
    for table in SEEDED_TABLES:
        if conn.execute(f"SELECT EXISTS (SELECT 1 FROM {table})").fetchone()[0]:
            raise SystemExit(f"{table} already holds rows: use an empty scratch database")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="write synthetic insight data to a local scratch database")
    parser.add_argument("database_url")
    parser.add_argument("--days", type=int, default=14)
    args = parser.parse_args(argv)
    _check_local(args.database_url)
    with psycopg.connect(args.database_url, autocommit=True) as conn:
        require_local_connection(conn)
        require_empty(conn)
        demo = seed_demo(conn, days=args.days)
    print(f"wrote {args.days} days up to {demo.today}: UNOs {', '.join(UNOS)}, participants {', '.join(PARTICIPANTS)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
