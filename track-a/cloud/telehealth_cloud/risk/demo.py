"""`telehealth-risk-demo`: a made-up participant with forecasts from a model file, to look at the forecast pages.

Everything here is invented: the participant's days and the story they tell (a calm stretch, a short bump, and a last
few days with a higher RHR, fewer steps, less sleep and more stress, so the pages have something to show). The model
is the one you give with `--model`; by default the synthetic file the tests use (tests/fixtures), which is fitted on
synthetic data and shows the format, not a real forecast. It is for a development database: it writes a participant
that does not exist, so it refuses any database that is not on this machine or the compose network, and it never
touches another participant's rows (`wearable_link` is not synced: only the demo user's own rows are written,
replaced and removed).

    telehealth-risk-demo seed [--model model.json] [--days 100] [--forecast-days 25] [--min-history-days N]
    telehealth-risk-demo remove

`seed` replaces a previous demo, then forecasts the last days with the model. Grafana's participant list comes from
heart rate samples, so a sample series is seeded too. A real `wearable load` syncs `wearable_link` to the
authorization registry, which does not know this participant, and so ends the demo.
"""

from __future__ import annotations

import argparse
import os
import random
import sys
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg
from psycopg.conninfo import conninfo_to_dict

from telehealth_cloud import wearable_store as store
from telehealth_cloud.garmin_record import SOURCE, digest
from telehealth_cloud.risk.forecast import load_forecaster
from telehealth_cloud.risk.predict import PredictReport, is_short, plan_forecasts, write_forecasts
from telehealth_cloud.wearable_decode import decode

USER = "synthetic-demo-user"  # a Garmin user id is an opaque string; this one cannot be mistaken for a real one
PARTICIPANT = "demo-1"
DEPLOYMENT = "demo"
LOCAL_HOSTS = {"", "localhost", "127.0.0.1", "::1", "db"}  # `db` is the compose service
LOCAL_OFFSET = timedelta(hours=8)  # a Taipei day starts at 16:00 UTC the day before
LATE_DAYS = 4  # the days at the end that drift
DEFAULT_MODEL = Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "risk_distribution_model.json"


def check_local(url: str | None) -> None:
    """Refuse a database that is not local. The host is what the connection would use, environment included."""
    params = conninfo_to_dict(url or "")
    hosts = (params.get("host") or os.environ.get("PGHOST") or "").split(",")
    addresses = (params.get("hostaddr") or os.environ.get("PGHOSTADDR") or "").split(",")
    for host in hosts:
        if host not in LOCAL_HOSTS and not host.startswith("/"):  # a path is a unix socket directory
            raise ValueError("refusing: the demo writes a made-up participant and its database is not on this machine")
    for address in addresses:
        if address not in {"", "127.0.0.1", "::1"}:
            raise ValueError("refusing: the demo writes a made-up participant and its database is not on this machine")


@dataclass(frozen=True)
class DemoDay:
    on: date
    rhr: int
    steps: int
    stress: int
    sleep_hours: float
    heart_rate: tuple[int, ...]  # one reading an hour


def synthetic_days(first: date, days: int, seed: int = 7) -> list[DemoDay]:
    rng = random.Random(seed)
    out = []
    for i in range(days):
        late, bump = i >= days - LATE_DAYS, i in (days - 20, days - 19)
        rhr = round(58 + rng.gauss(0, 1.2) + (5 if late else 0) + (3 if bump else 0))
        out.append(
            DemoDay(
                on=first + timedelta(i),
                rhr=rhr,
                steps=int(8000 + rng.gauss(0, 1500) - (3500 if late else 0)),
                stress=round(30 + rng.gauss(0, 5) + (14 if late else 0)),
                sleep_hours=round(7.2 + rng.gauss(0, 0.6) - (1.4 if late else 0), 2),
                heart_rate=tuple(max(rhr, round(rhr + 14 + rng.gauss(0, 8))) for _ in range(24)),
            )
        )
    return out


def day_start(day: date) -> int:
    return int((datetime(day.year, day.month, day.day, tzinfo=UTC) - LOCAL_OFFSET).timestamp())


def records(day: DemoDay) -> tuple[tuple[str, dict[str, Any]], ...]:
    """The two summaries of a day, in the shape the Garmin push has."""
    start = day_start(day.on)
    common = {"userId": USER, "calendarDate": day.on.isoformat(), "startTimeOffsetInSeconds": int(LOCAL_OFFSET.total_seconds())}
    daily = {
        **common,
        "summaryId": f"demo-daily-{start}",
        "startTimeInSeconds": start,
        "durationInSeconds": 86_400,
        "steps": day.steps,
        "restingHeartRateInBeatsPerMinute": day.rhr,
        "averageStressLevel": day.stress,
        "timeOffsetHeartRateSamples": {str(3600 * hour): bpm for hour, bpm in enumerate(day.heart_rate)},
    }
    asleep = int(day.sleep_hours * 3600)
    sleep = {
        **common,
        "summaryId": f"demo-sleep-{start}",
        "startTimeInSeconds": start - 7200,
        "durationInSeconds": asleep,
        "validation": "AUTO_FINAL",
    }
    return (("dailies", daily), ("sleeps", sleep))


def remove(conn: psycopg.Connection) -> int:
    """Delete everything of the demo user, forecasts included. Returns the rows deleted."""
    with conn.transaction():
        return store.delete_users(conn, SOURCE, [USER])


def seed(
    conn: psycopg.Connection,
    *,
    today: date,
    model: str | os.PathLike[str] = DEFAULT_MODEL,
    days: int = 100,
    forecast_days: int = 25,
    min_history_days: int | None = None,
) -> PredictReport:
    """Replace the demo participant with `days` days that end yesterday, and forecast the last `forecast_days` with
    the `risk-model.v2` file `model`.

    `min_history_days` forecasts on a shorter history than the model was trained to need, the way a proof of concept
    with a few days of real data would (try `days=8, forecast_days=5, min_history_days=3`).

    `conn` must be in autocommit mode (the forecasts are written under the loader's lock)."""
    if not 1 <= forecast_days <= days:
        raise ValueError("forecast days must be between 1 and the days seeded")
    forecaster = load_forecaster(model, min_history_days=min_history_days)  # first: a bad file stops before the database changes
    first = today - timedelta(days)
    received = datetime.now(UTC)
    remove(conn)
    with conn.transaction():
        conn.execute(
            "INSERT INTO wearable_link (source, source_user_id, participant_id, deployment_id, valid_from, valid_to)"
            " VALUES (%s, %s, %s, %s, %s, NULL)",
            (SOURCE, USER, PARTICIPANT, DEPLOYMENT, datetime.fromtimestamp(day_start(first) - 86_400, UTC)),
        )
        for day in synthetic_days(first, days):
            for summary_type, record in records(day):
                store.adopt(conn, store.Received(USER, decode(summary_type, record), record, digest(record), received))
    planned, _ = plan_forecasts(conn, forecaster, as_of=today - timedelta(1), days=forecast_days)
    mine = [item for item in planned if item.user == USER]  # another participant's days are not forecast for a demo
    return PredictReport(
        users=1,
        forecast=len(mine),
        skipped=forecast_days - len(mine),
        short=sum(is_short(item.forecast) for item in mine),
        rows=write_forecasts(conn, forecaster, mine),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="telehealth-risk-demo", description=__doc__.split("\n\n")[0])
    parser.add_argument("--database-url", help="a local telemetry store; default: TELEHEALTH_DATABASE_URL")
    commands = parser.add_subparsers(dest="command", required=True)
    seeded = commands.add_parser("seed", help="replace the demo participant and forecast its last days")
    seeded.add_argument("--model", default=str(DEFAULT_MODEL), help="a risk-model.v2 file (default: the synthetic one the tests use)")
    seeded.add_argument("--days", type=int, default=100)
    seeded.add_argument("--forecast-days", type=int, default=25)
    seeded.add_argument("--min-history-days", type=int, help="forecast on fewer days of history than the model was trained to need")
    commands.add_parser("remove", help="delete the demo participant and its forecasts")
    args = parser.parse_args(argv)
    url = args.database_url or os.environ.get("TELEHEALTH_DATABASE_URL")
    try:
        if not url:
            raise ValueError("no database: give --database-url or set TELEHEALTH_DATABASE_URL")
        check_local(url)
        with psycopg.connect(url, autocommit=True) as conn:
            if args.command == "remove":
                print(f"deleted {remove(conn)} rows")
                return 0
            report = seed(
                conn,
                today=datetime.now(UTC).date(),
                model=args.model,
                days=args.days,
                forecast_days=args.forecast_days,
                min_history_days=args.min_history_days,
            )
    except ValueError as error:
        print(error, file=sys.stderr)
        return 2
    print(f"forecast {report.forecast} days of {PARTICIPANT} ({report.skipped} without enough history), rows written {report.rows}")
    if report.short:
        print(f"{report.short} of them rest on fewer days of history than the model was trained to need")
    print("made-up participant: see risk_distribution_attributed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
