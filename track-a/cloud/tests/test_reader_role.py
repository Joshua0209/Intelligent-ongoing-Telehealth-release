"""The read-only role dashboards connect as: what it can read in each store, what it cannot do, and that it cannot
hold up the app.

Grafana lets any org member run arbitrary SQL through the datasource, so everything here is written from the point
of view of a hostile Viewer holding a pooled session as `telehealth_reader`."""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from telehealth_cloud import db as db_module
from telehealth_cloud.batch import parse_batch
from telehealth_cloud.cli import main
from telehealth_cloud.config import Settings
from telehealth_cloud.db import CONTROL_MIGRATIONS, READER_ROLE, TELEMETRY_MIGRATIONS, migrate, open_pool
from telehealth_cloud.fake_pi import make_batch, make_sample
from telehealth_cloud.reconcile import Outcome, reconcile_once
from telehealth_cloud.store import Store

from .conftest import scratch_database

PASSWORD = "reader-test-pw"
# The constants the app once coordinated on with advisory locks. Any role can take advisory locks, so a test that
# holds them is a test that the app no longer depends on them.
MIGRATION_KEY = 7_414_201
RECONCILE_KEY = 7_414_202
BATCH_KEY = "uno-1\x1fdep-1\x1fb-held"
WAIT_S = 20


@pytest.fixture
def stores() -> Iterator[tuple[str, str]]:
    """Two fresh databases, migrated by `migrate` itself, which is what gives the role its login."""
    with pytest.MonkeyPatch.context() as patch:
        telemetry, control = scratch_database("reader_t", None), scratch_database("reader_c", CONTROL_MIGRATIONS)
        urls = (next(telemetry), next(control))
        patch.setenv("TELEHEALTH_READER_PASSWORD", PASSWORD)
        try:
            assert main(["--database-url", urls[0], "--control-database-url", urls[1], "migrate"]) == 0
            yield urls
        finally:
            for generator in (telemetry, control):
                next(generator, None)  # runs the drop in its `finally`


def as_reader(url: str) -> psycopg.Connection:
    return psycopg.connect(make_conninfo(url, user=READER_ROLE, password=PASSWORD), autocommit=True)


def test_the_reader_sees_what_a_dashboard_shows_and_nothing_that_authenticates_or_writes(stores: tuple[str, str]):
    telemetry_url, control_url = stores
    with as_reader(telemetry_url) as telemetry:
        assert telemetry.execute("SELECT count(*) FROM telemetry_point").fetchone() == (0,)
        assert telemetry.execute("SELECT count(*) FROM latest_metric").fetchone() == (0,)
        for table in ("batch_payload", "batch_receipt", "rule_outbox"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                telemetry.execute(f"SELECT * FROM {table}")
        # The role's read-only default is a setting the session can undo; what must hold is the missing privilege.
        telemetry.execute("SET default_transaction_read_only = off")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            telemetry.execute("INSERT INTO metric_catalog VALUES ('x', 'x', 'x', 0, 1, ARRAY['avg'])")
        assert telemetry.execute("SHOW statement_timeout").fetchone() == ("15s",)

    with as_reader(control_url) as control:
        assert control.execute("SELECT count(*) FROM device_presence").fetchone() == (0,)
        assert control.execute("SELECT count(*) FROM deployment").fetchone() == (0,)
        for table in ("claim", "reporter_certificate", "query_token"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                control.execute(f"SELECT * FROM {table}")
        control.execute("SET default_transaction_read_only = off")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            control.execute("UPDATE reporter SET status = 'disabled'")


def test_the_reader_sees_attributed_wearable_values_only_and_never_the_tables_behind_them(stores: tuple[str, str]):
    telemetry_url, _ = stores
    with psycopg.connect(telemetry_url, autocommit=True) as app:
        app.execute(
            "INSERT INTO wearable_link VALUES ('garmin', 'u1', 'p-1', 'dep-1', '2026-11-01T00:00:00Z', '2026-11-02T00:00:00Z')"
        )
        for at, value in (("2026-11-01T12:00:00Z", 60), ("2026-11-03T12:00:00Z", 72)):  # the second lies after the period
            app.execute(
                "INSERT INTO wearable_sample (source, source_user_id, metric_id, sample_at, value, quality, summary_type,"
                " summary_start, summary_variant) VALUES ('garmin', 'u1', 'heart_rate', %s, %s, 'valid', 'epochs', %s, '')",
                (at, value, at),
            )
    with as_reader(telemetry_url) as reader:
        assert reader.execute("SELECT participant_id, value FROM wearable_sample_attributed").fetchall() == [("p-1", 60.0)]
        # A condition of the reader's own must not run on the unattributed row (72): it would raise division by zero.
        assert reader.execute("SELECT count(*) FROM wearable_sample_attributed WHERE 1 / (value - 72) > 0").fetchone() == (0,)
        assert reader.execute("SELECT count(*) FROM wearable_sleep_effective").fetchone() == (0,)
        for table in ("wearable_sample", "wearable_summary", "wearable_link", "wearable_conflict", "wearable_loaded_object"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                reader.execute(f"SELECT * FROM {table}")


def test_the_reader_sees_attributed_summaries_of_drawn_types_and_loader_status_without_user_ids(stores: tuple[str, str]):
    telemetry_url, _ = stores
    with psycopg.connect(telemetry_url, autocommit=True) as app:
        app.execute(
            "INSERT INTO wearable_link VALUES ('garmin', 'u1', 'p-1', 'dep-1', '2026-11-01T00:00:00Z', '2026-11-03T00:00:00Z')"
        )
        for summary_type, start, duration in (
            ("dailies", "2026-11-01T12:00:00Z", 3600),  # inside the period
            ("dailies", "2026-11-02T23:00:00Z", 7200),  # ends after the period: belongs to nobody
            ("activityDetails", "2026-11-01T13:00:00Z", 3600),  # inside, but a type no dashboard draws (it carries GPS)
        ):
            app.execute(
                "INSERT INTO wearable_summary VALUES ('garmin', 'u1', %s, %s, '', %s, NULL, '{}', 'd', %s)",
                (summary_type, start, duration, start),
            )
        app.execute("INSERT INTO wearable_loaded_object (object_key) VALUES ('raw/garmin/user=u1/dailies/a.json')")
        app.execute(
            "INSERT INTO wearable_conflict (source, source_user_id, summary_type, start_time, variant, old_digest,"
            " old_received_at, new_digest, new_received_at, adopted)"
            " VALUES ('garmin', 'u1', 'dailies', '2026-11-01T12:00:00Z', '', 'old', '2026-11-01T13:00:00Z', 'new',"
            " '2026-11-01T14:00:00Z', 'new')"
        )
    with as_reader(telemetry_url) as reader:
        assert reader.execute("SELECT summary_type, participant_id, duration_s FROM wearable_summary_attributed").fetchall() == [
            ("dailies", "p-1", 3600)
        ]
        # A condition of the reader's own must not run on the unattributed row (7200): it would raise division by zero.
        assert reader.execute("SELECT count(*) FROM wearable_summary_attributed WHERE 1 / (duration_s - 7200) > 0").fetchone() == (0,)
        assert reader.execute("SELECT summary_type, summaries, users FROM wearable_summary_status ORDER BY 1").fetchall() == [
            ("activityDetails", 1, 1),
            ("dailies", 2, 1),
        ]
        assert reader.execute("SELECT objects_loaded, conflicts FROM wearable_loader_status").fetchone() == (1, 1)
        assert reader.execute("SELECT summary_type, adopted FROM wearable_conflict_review").fetchall() == [("dailies", "new")]
        for view, hidden in (
            ("wearable_summary_status", {"source_user_id", "record"}),
            ("wearable_loader_status", {"object_key", "source_user_id"}),
            ("wearable_conflict_review", {"source_user_id", "old_digest", "new_digest"}),
        ):
            columns = {column.name for column in reader.execute(f"SELECT * FROM {view}").description}
            assert not columns & hidden, (view, columns & hidden)


def test_the_reader_sees_attributed_forecast_distributions_without_the_user_id_or_the_model_input(stores: tuple[str, str]):
    telemetry_url, _ = stores
    with psycopg.connect(telemetry_url, autocommit=True) as app:
        app.execute(
            "INSERT INTO wearable_link VALUES ('garmin', 'u1', 'p-1', 'dep-1', '2026-11-01T00:00:00Z', '2026-11-03T00:00:00Z')"
        )
        for origin, expected in (("2026-11-01", 63.0), ("2026-11-03", 65.0)):  # the second day starts when the period ends
            app.execute(
                "INSERT INTO risk_distribution (source, source_user_id, origin_date, origin_start_time, origin_duration_s,"
                ' baseline_bpm, rhr_offset, probabilities, expected_rhr, p10_rhr, p90_rhr, "references", contributions,'
                " expected_reference, expected_shift, features, model_id, model_version, feature_set)"
                " VALUES ('garmin', 'u1', %s, %s, 86400, 62.5, 63, %s, %s, 61, 66, '{}', '{}', '{}', '{}', '{\"dev0\": 4}',"
                " 'lgbm-d1', 'v1', 'sg-v1')",
                (origin, f"{origin}T00:00:00Z", [0.05] * 20, expected),
            )
    with as_reader(telemetry_url) as reader:
        assert reader.execute("SELECT participant_id, expected_rhr, cardinality(probabilities) FROM risk_distribution_attributed").fetchall() == [
            ("p-1", 63.0, 20)
        ]
        # A condition of the reader's own must not run on the unattributed row (65): it would raise division by zero.
        assert reader.execute("SELECT count(*) FROM risk_distribution_attributed WHERE 1 / (expected_rhr - 65) > 0").fetchone() == (0,)
        columns = {column.name for column in reader.execute("SELECT * FROM risk_distribution_attributed").description}
        assert not columns & {"source", "source_user_id", "features", "origin_start_time", "origin_duration_s"}
        assert {"references", "contributions", "expected_reference", "expected_shift", "rhr_offset", "participant_id"} <= columns
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            reader.execute("SELECT * FROM risk_distribution")


def test_migrating_retires_the_hand_made_grafana_role_of_the_first_aws_dashboard():
    with empty_database() as url:
        migrate(url)
        with psycopg.connect(url, autocommit=True) as admin:
            admin.execute("DROP ROLE IF EXISTS grafana_ro")
            admin.execute("CREATE ROLE grafana_ro LOGIN PASSWORD 'old'")
            admin.execute("GRANT SELECT ON telemetry_point TO grafana_ro")
            admin.execute("DELETE FROM schema_migrations WHERE version = '008_retire_grafana_ro.sql'")
        assert migrate(url) == ["008_retire_grafana_ro.sql"]
        with psycopg.connect(url, autocommit=True) as admin:
            assert admin.execute("SELECT count(*) FROM pg_roles WHERE rolname = 'grafana_ro'").fetchone() == (0,)


def test_a_session_of_the_reader_is_bounded_by_the_role_defaults_in_both_stores(stores: tuple[str, str]):
    for url in stores:
        with as_reader(url) as reader:
            settings = {
                name: reader.execute("SELECT current_setting(%s)", (name,)).fetchone()[0]
                for name in (
                    "statement_timeout",
                    "lock_timeout",
                    "idle_in_transaction_session_timeout",
                    "idle_session_timeout",
                    "default_transaction_read_only",
                )
            }
            assert settings == {
                "statement_timeout": "15s",
                "lock_timeout": "5s",
                "idle_in_transaction_session_timeout": "30s",
                "idle_session_timeout": "15min",
                "default_transaction_read_only": "on",
            }
            assert reader.execute("SELECT rolconnlimit FROM pg_roles WHERE rolname = current_user").fetchone() == (12,)


# -- what the reader cannot do ------------------------------------------------------------------------------


def test_the_reader_cannot_signal_other_sessions_or_copy_data_in_or_out_or_create_objects(stores: tuple[str, str]):
    telemetry_url, control_url = stores
    with psycopg.connect(telemetry_url, autocommit=True) as app, as_reader(telemetry_url) as reader:
        app_pid, app_role = app.execute("SELECT pg_backend_pid(), current_user").fetchone()
        for function in ("pg_terminate_backend", "pg_cancel_backend"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                reader.execute(f"SELECT {function}(%s)", (app_pid,))
        assert app.execute("SELECT 1").fetchone() == (1,)  # the app's session is still there

        reader.execute("SET default_transaction_read_only = off")  # a session can undo it: privileges must hold

        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            with reader.cursor().copy("COPY metric_catalog FROM STDIN"):
                pass
        for statement in (
            "COPY (SELECT 1) TO PROGRAM 'true'",
            "COPY (SELECT 1) TO '/tmp/telehealth-reader-copy'",
            "COPY batch_payload TO STDOUT",
            "CREATE TABLE public.reader_made (i int)",
            "CREATE SCHEMA reader_made",
            "CREATE FUNCTION public.reader_made() RETURNS int LANGUAGE sql AS 'SELECT 1'",
            "CREATE EXTENSION btree_gist",
            "DROP TABLE metric_catalog",
            "ALTER TABLE metric_catalog ADD COLUMN reader_made int",
            f"SET ROLE {app_role}",
            f"SET SESSION AUTHORIZATION {app_role}",
        ):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                reader.execute(statement)

    with as_reader(control_url) as reader:
        reader.execute("SET default_transaction_read_only = off")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            reader.execute("CREATE TABLE public.reader_made (i int)")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            reader.execute("COPY query_token TO STDOUT")


# -- the reader cannot hold up the app ----------------------------------------------------------------------
#
# Advisory locks are executable by PUBLIC. The privilege is on pg_catalog functions, so only a superuser can revoke
# it: the migration does where it can (the telemetry store's and the local compose's role is one), and an RDS master
# user cannot. Where it stays, a reader can take any advisory lock and keep it for the life of its pooled session, so
# the app coordinates on locks the reader has no privilege to take: rows and tables it cannot touch. The tests below
# hold every advisory lock the old code used, and then some, from a reader, after putting back the privilege.

LOCK_FUNCTIONS = (
    "SELECT oid::regprocedure::text FROM pg_proc WHERE pronamespace = 'pg_catalog'::regnamespace"
    " AND proname ~ '^pg_(try_)?advisory_(xact_)?lock(_shared)?$'"
)


def open_advisory_locks(url: str) -> None:
    """Put the PUBLIC privilege back in one store: the state of a database whose owner cannot revoke it."""
    with psycopg.connect(url, autocommit=True) as admin:
        for (function,) in admin.execute(LOCK_FUNCTIONS).fetchall():
            admin.execute(f"GRANT EXECUTE ON FUNCTION {function} TO PUBLIC")


@pytest.fixture
def stores_without_revoke(stores: tuple[str, str]) -> tuple[str, str]:
    for url in stores:
        open_advisory_locks(url)
    return stores


def hostile_locks() -> tuple[str, ...]:
    """What a hostile reader runs: the old fixed keys, the old per-batch key, and every small integer in the
    exclusive and shared, session and (int4, int4) forms (the shape of any slot number a table-based design uses)."""
    return (
        f"SELECT pg_advisory_lock({MIGRATION_KEY}), pg_advisory_lock({RECONCILE_KEY})",
        f"SELECT pg_advisory_lock(hashtextextended('{BATCH_KEY}', 0))",
        "SELECT pg_advisory_lock(g) FROM generate_series(0, 1023) g",
        "SELECT pg_advisory_lock_shared(g) FROM generate_series(0, 1023) g",
        "SELECT pg_advisory_lock(0, g) FROM generate_series(0, 1023) g",
    )


@contextmanager
def reader_holding(url: str) -> Iterator[psycopg.Connection]:
    """A reader session that has taken the hostile locks and keeps them by staying open."""
    with as_reader(url) as reader:
        for statement in hostile_locks():
            reader.execute(statement)
        held = reader.execute("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND pid = pg_backend_pid()")
        assert held.fetchone()[0] > 3_000  # the locks are really held
        yield reader


def run_threads(targets: list[Callable[[], object]]) -> list[object]:
    """Run each target in a thread; fail when one does not return: it waits on a lock the reader holds."""
    outcomes: list[object] = [None] * len(targets)

    def wrap(index: int, target: Callable[[], object]) -> Callable[[], None]:
        def run() -> None:
            try:
                outcomes[index] = target()
            except BaseException as error:  # re-raised in the test thread
                outcomes[index] = error

        return run

    threads = [threading.Thread(target=wrap(i, target), daemon=True) for i, target in enumerate(targets)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(WAIT_S)
    assert not any(thread.is_alive() for thread in threads), "blocked behind an advisory lock held by the reader"
    for outcome in outcomes:
        if isinstance(outcome, BaseException):
            raise outcome
    return outcomes


@contextmanager
def empty_database(owner: str | None = None, suffix: str = "") -> Iterator[str]:
    """A database nothing is migrated in: the reader can connect to it and, as in any new database, take advisory locks."""
    admin_url = os.environ.get("TELEHEALTH_TEST_DATABASE_URL")
    if not admin_url:
        message = "set TELEHEALTH_TEST_DATABASE_URL to a TimescaleDB server (see README)"
        if os.environ.get("CI"):
            pytest.fail(message)  # a skipped database test would pass silently in CI
        pytest.skip(message)
    name = f"telehealth_reader_empty_{os.getpid()}{suffix}"
    with psycopg.connect(admin_url, autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{name}"' + (f' OWNER "{owner}"' if owner else ""))
    try:
        yield make_conninfo(admin_url, dbname=name)
    finally:
        with psycopg.connect(admin_url, autocommit=True) as admin:
            admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


@pytest.mark.parametrize("directory", [TELEMETRY_MIGRATIONS, CONTROL_MIGRATIONS])
def test_a_reader_holding_advisory_locks_cannot_stall_migrate_even_when_two_runs_race(stores, directory):
    with empty_database() as url, reader_holding(url):
        runs = run_threads([lambda: migrate(url, directory), lambda: migrate(url, directory)])
        applied = [name for run in runs for name in run]
        assert applied and len(applied) == len(set(applied)), "each migration is applied by exactly one of the two runs"
        assert migrate(url, directory) == []  # a second run finds nothing to do


def test_a_reader_holding_advisory_locks_cannot_stall_ingest_of_any_batch(stores_without_revoke: tuple[str, str]):
    telemetry_url, control_url = stores_without_revoke
    now = datetime(2026, 12, 8, 7, 0, tzinfo=UTC)
    records = [make_sample("s1", 0, now - timedelta(minutes=2))]
    batch = parse_batch(make_batch("uno-1", "dep-1", "b-held", now - timedelta(minutes=1), records), None, now)
    pool = open_pool(telemetry_url, Settings(database_url=telemetry_url, control_database_url=control_url))
    try:
        store = Store(pool, clock=lambda: now)
        with reader_holding(telemetry_url):
            (receipt,) = run_threads([lambda: store.accept(batch)])
            assert receipt.record_count == 1
            (again,) = run_threads([lambda: store.accept(batch)])  # the resend is answered from the receipt
            assert again == receipt
    finally:
        pool.close()


def test_a_reader_holding_advisory_locks_cannot_make_the_reconciler_skip_its_turn(stores_without_revoke: tuple[str, str]):
    telemetry_url, control_url = stores_without_revoke
    with (
        psycopg.connect(control_url, autocommit=True) as control,
        psycopg.connect(telemetry_url, autocommit=True) as telemetry,
        reader_holding(control_url),
    ):
        (outcome,) = run_threads([lambda: reconcile_once(control, telemetry, datetime.now(UTC))])
        assert outcome == Outcome()


def test_the_reader_cannot_take_advisory_locks_where_the_migrating_role_could_revoke_them(stores: tuple[str, str]):
    calls = (
        "pg_advisory_lock(1)",
        "pg_advisory_lock(1, 1)",
        "pg_advisory_lock_shared(1)",
        "pg_advisory_lock_shared(1, 1)",
        "pg_try_advisory_lock(1)",
        "pg_try_advisory_lock(1, 1)",
        "pg_try_advisory_lock_shared(1)",
        "pg_try_advisory_lock_shared(1, 1)",
        "pg_advisory_xact_lock(1)",
        "pg_advisory_xact_lock(1, 1)",
        "pg_advisory_xact_lock_shared(1)",
        "pg_advisory_xact_lock_shared(1, 1)",
        "pg_try_advisory_xact_lock(1)",
        "pg_try_advisory_xact_lock(1, 1)",
        "pg_try_advisory_xact_lock_shared(1)",
        "pg_try_advisory_xact_lock_shared(1, 1)",
    )
    for url in stores:
        with as_reader(url) as reader:
            for call in calls:
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    reader.execute(f"SELECT {call}")
        with psycopg.connect(url, autocommit=True) as app:  # the migrating (super)user still can
            assert app.execute("SELECT pg_try_advisory_lock(1)").fetchone() == (True,)


@pytest.mark.parametrize(
    "store, tables",
    [(0, ("schema_migrations", "batch_lock")), (1, ("schema_migrations", "coordination_lock"))],
    ids=["telemetry", "control"],
)
def test_the_reader_cannot_read_or_lock_what_the_app_coordinates_on(stores, store, tables):
    with as_reader(stores[store]) as reader:
        reader.execute("SET default_transaction_read_only = off")  # a session can undo it: privileges must hold
        for table in tables:
            for statement in (f"SELECT * FROM {table}", f"SELECT * FROM {table} FOR UPDATE", f"SELECT * FROM {table} FOR SHARE"):
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    reader.execute(statement)
            for mode in ("ACCESS SHARE", "ROW SHARE", "ROW EXCLUSIVE", "SHARE", "ACCESS EXCLUSIVE"):
                with reader.transaction(), pytest.raises(psycopg.errors.InsufficientPrivilege):
                    reader.execute(f"LOCK TABLE {table} IN {mode} MODE")


def test_an_open_reader_transaction_makes_a_migration_fail_after_its_lock_timeout_and_a_retry_succeed(
    stores: tuple[str, str], tmp_path, monkeypatch
):
    """What a reader can still do: keep ACCESS SHARE on a table it may read, which blocks DDL on it. The migration gives
    up instead of queueing, so the writers queued behind it are released, and nothing of it is recorded."""
    telemetry_url, _ = stores
    (tmp_path / "900_probe.sql").write_text("ALTER TABLE telemetry_point ADD COLUMN probe INTEGER;")
    monkeypatch.setattr(db_module, "_DDL_LOCK_TIMEOUT", "1s")
    with as_reader(telemetry_url) as reader:
        with reader.transaction():
            reader.execute("SELECT count(*) FROM telemetry_point")
            started = time.monotonic()
            with pytest.raises(psycopg.errors.LockNotAvailable):
                migrate(telemetry_url, str(tmp_path))
            assert time.monotonic() - started < WAIT_S
        with psycopg.connect(telemetry_url, autocommit=True) as app:
            assert app.execute("SELECT count(*) FROM schema_migrations WHERE version = '900_probe.sql'").fetchone() == (0,)
        assert migrate(telemetry_url, str(tmp_path)) == ["900_probe.sql"]


@pytest.fixture
def owner_role() -> Iterator[str]:
    """A login that is no superuser, like an RDS master user: it can create roles and databases and owns what it makes."""
    name = "telehealth_test_owner"
    with psycopg.connect(os.environ["TELEHEALTH_TEST_DATABASE_URL"], autocommit=True) as admin:
        admin.execute(f"DROP ROLE IF EXISTS {name}")
        admin.execute(f"CREATE ROLE {name} LOGIN CREATEROLE PASSWORD '{PASSWORD}'")
        # What PostgreSQL 16 gives the role's creator when this owner is the one that first migrates.
        admin.execute(f"GRANT {READER_ROLE} TO {name} WITH ADMIN OPTION")
        try:
            yield name
        finally:
            admin.execute(f"DROP ROLE IF EXISTS {name}")


def test_migrate_works_for_a_database_owner_that_is_no_superuser_and_leaves_advisory_locks_to_the_reader(
    stores: tuple[str, str], owner_role: str
):
    with empty_database(owner_role) as url:
        owner_url = make_conninfo(url, user=owner_role, password=PASSWORD)
        applied = migrate(owner_url, CONTROL_MIGRATIONS)
        assert applied[-1] == "006_coordination_lock.sql"
        assert migrate(owner_url, CONTROL_MIGRATIONS) == []
        with as_reader(url) as reader:  # the limit: REVOKE on pg_catalog needs a superuser, so it was not done
            assert reader.execute("SELECT pg_try_advisory_lock(1)").fetchone() == (True,)
            assert reader.execute("SELECT count(*) FROM device_presence").fetchone() == (0,)
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                reader.execute("SELECT * FROM coordination_lock")
