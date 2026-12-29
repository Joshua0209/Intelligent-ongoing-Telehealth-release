"""Connection pool and schema migrations."""

from __future__ import annotations

from importlib import resources
from importlib.resources.abc import Traversable

import psycopg
from psycopg import sql
from psycopg_pool import ConnectionPool

from telehealth_cloud.config import Settings

# A migration's DDL waits behind a long transaction holding the table (a dashboard reader's open query), and every
# query queued behind the DDL waits too, ingest included. After this long the run fails and the operator retries.
_DDL_LOCK_TIMEOUT = "10s"


def open_pool(database_url: str, settings: Settings, *, read_only: bool = False) -> ConnectionPool:
    """Open without waiting: with the database down, requests answer 503 until it returns.

    `read_only` makes every transaction of the pool read-only unless it says otherwise, for services that must not write."""
    pool = ConnectionPool(
        database_url,
        kwargs={"options": "-c default_transaction_read_only=on"} if read_only else None,
        min_size=1,
        max_size=settings.pool_max,
        timeout=settings.pool_timeout_s,
        check=ConnectionPool.check_connection,
        open=False,
    )
    pool.open()
    return pool


TELEMETRY_MIGRATIONS = "migrations"
CONTROL_MIGRATIONS = "migrations_control"


def migrate(database_url: str, directory: str = TELEMETRY_MIGRATIONS) -> list[str]:
    """Apply the migrations of one store that are not recorded yet, each in its own transaction.

    `directory` is the package folder: the telemetry store and the control store are separate databases
    with separate schemas. Returns the names applied now."""
    migrations = sorted(
        (entry for entry in resources.files("telehealth_cloud").joinpath(directory).iterdir() if entry.name.endswith(".sql")),
        key=lambda entry: entry.name,
    )
    applied_now: list[str] = []
    with psycopg.connect(database_url, autocommit=True) as conn:
        _create_ledger(conn)
        done = {row[0] for row in conn.execute("SELECT version FROM schema_migrations")}
        for entry in migrations:
            if entry.name not in done and _apply(conn, entry):
                applied_now.append(entry.name)
    return applied_now


def _create_ledger(conn: psycopg.Connection) -> None:
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            " version TEXT PRIMARY KEY, applied_at TIMESTAMPTZ NOT NULL DEFAULT now())"
        )
    except (psycopg.errors.UniqueViolation, psycopg.errors.DuplicateTable):
        pass  # another run created it at the same moment: IF NOT EXISTS does not cover that race


def _apply(conn: psycopg.Connection, entry: Traversable) -> bool:
    """Apply one migration unless a concurrent run has; False when it had.

    Runs serialise on a lock on the ledger table, not on an advisory lock: the role dashboards connect as can take
    any advisory lock and keep it for the life of its session, but it has no privilege on this table, and the lock
    ends with the transaction. The ledger is read again under the lock, so the loser finds the winner's row."""
    with conn.transaction():
        conn.execute("LOCK TABLE schema_migrations IN SHARE ROW EXCLUSIVE MODE")
        if conn.execute("SELECT 1 FROM schema_migrations WHERE version = %s", (entry.name,)).fetchone():
            return False
        conn.execute("SELECT set_config('lock_timeout', %s, true)", (_DDL_LOCK_TIMEOUT,))
        conn.execute(entry.read_text(encoding="utf-8"))
        conn.execute("INSERT INTO schema_migrations (version) VALUES (%s)", (entry.name,))
    return True


READER_ROLE = "telehealth_reader"


def set_reader_password(database_url: str, password: str) -> None:
    """Give the read-only role a login. A utility statement takes no bind parameters, hence the composition.

    The statement carries the SCRAM verifier, not the password, so the password does not reach the server's logs."""
    with psycopg.connect(database_url, autocommit=True) as conn:
        verifier = conn.pgconn.encrypt_password(password.encode(), READER_ROLE.encode(), b"scram-sha-256").decode()
        conn.execute(sql.SQL("ALTER ROLE {} WITH LOGIN PASSWORD {}").format(sql.Identifier(READER_ROLE), sql.Literal(verifier)))
