"""SQLite storage (WAL). Column names follow the shared contract in docs/track-a/system-design.md.

Every write method must run inside `Store.transaction()`. A row is saved
only when its transaction commits; nothing is reported as saved earlier.
"""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .protocol import Sample

SCHEMA_VERSION = 6
_OPEN_TIMEOUT_S = 5.0
_WAL_RETRY_S = 0.01

_SCHEMA = """
CREATE TABLE streams (
  device_id        TEXT NOT NULL,
  stream_no        INTEGER NOT NULL,
  stream_id        TEXT NOT NULL,
  open_reason      TEXT NOT NULL CHECK (open_reason IN ('boot', 'port_open', 'seq_rollback')),
  opened_at        TEXT,
  time_quality     TEXT NOT NULL,
  boot_id          TEXT NOT NULL,
  mono_ms          INTEGER NOT NULL,
  firmware_version TEXT,
  sensor_revision  TEXT,
  interval_ms      INTEGER,
  config_version   TEXT,
  origin           TEXT NOT NULL,
  port             TEXT NOT NULL,
  PRIMARY KEY (device_id, stream_no),
  UNIQUE (device_id, stream_id)
);

CREATE TABLE raw_lines (
  id               INTEGER PRIMARY KEY AUTOINCREMENT,
  device_id        TEXT NOT NULL,
  stream_id        TEXT,
  raw              BLOB NOT NULL,
  status           TEXT NOT NULL CHECK (status IN ('accepted', 'rejected')),
  reject_reason    TEXT,
  edge_received_at TEXT,
  time_quality     TEXT NOT NULL,
  boot_id          TEXT NOT NULL,
  mono_ms          INTEGER NOT NULL
);
CREATE INDEX raw_lines_device ON raw_lines (device_id, id);

CREATE TABLE samples (
  id               INTEGER PRIMARY KEY AUTOINCREMENT,
  device_id        TEXT NOT NULL,
  stream_id        TEXT NOT NULL,
  seq              INTEGER NOT NULL,
  uptime_ms        INTEGER NOT NULL,
  temp_c           REAL,
  temp_quality     TEXT NOT NULL,
  rh_pct           REAL,
  rh_quality       TEXT NOT NULL,
  light_raw        INTEGER,
  light_quality    TEXT NOT NULL,
  edge_received_at TEXT,
  time_quality     TEXT NOT NULL,
  boot_id          TEXT NOT NULL,
  mono_ms          INTEGER NOT NULL,
  firmware_version TEXT,
  sensor_revision  TEXT,
  config_version   TEXT,
  raw_line_id      INTEGER NOT NULL REFERENCES raw_lines (id),
  UNIQUE (device_id, stream_id, seq)
);
CREATE INDEX samples_device_time ON samples (device_id, edge_received_at);
CREATE INDEX samples_device_boot ON samples (device_id, boot_id, mono_ms);

CREATE TABLE events (
  id               INTEGER PRIMARY KEY AUTOINCREMENT,
  device_id        TEXT NOT NULL,
  event_type       TEXT NOT NULL,
  stream_id        TEXT,
  after_sample_id  INTEGER NOT NULL,
  observed_at      TEXT,
  time_quality     TEXT NOT NULL,
  boot_id          TEXT NOT NULL,
  mono_ms          INTEGER NOT NULL,
  detail           TEXT NOT NULL
);
CREATE INDEX events_device ON events (device_id, after_sample_id);

CREATE TABLE collector_state (
  device_id            TEXT PRIMARY KEY,
  running              INTEGER NOT NULL,
  pid                  INTEGER NOT NULL,
  boot_id              TEXT NOT NULL,
  heartbeat_mono_ms    INTEGER NOT NULL,
  heartbeat_interval_s REAL NOT NULL,
  usb_state            TEXT NOT NULL,
  usb_observed_mono_ms INTEGER,
  port                 TEXT NOT NULL,
  origin               TEXT NOT NULL,
  write_errors         INTEGER NOT NULL
);
"""

# Version 2: cloud delivery (docs/track-a/system-design.md, "交付確認與失敗"). Only adds tables, so a
# version 1 file keeps every row it has; rows saved before a deployment was configured stay local.
_UPLINK_SCHEMA = """
CREATE TABLE IF NOT EXISTS uplink_batches (
  batch_no          INTEGER PRIMARY KEY AUTOINCREMENT,
  batch_id          TEXT NOT NULL UNIQUE,
  device_id         TEXT NOT NULL,
  deployment_id     TEXT NOT NULL,
  batch_created_at  TEXT NOT NULL,
  record_count      INTEGER NOT NULL,
  -- The frozen bytes, kept until the cloud accepts them; every resend sends exactly these.
  body              BLOB,
  digest            TEXT NOT NULL,
  state             TEXT NOT NULL CHECK (state IN ('pending', 'accepted', 'quarantined')),
  attempts          INTEGER NOT NULL DEFAULT 0,
  last_status       INTEGER,
  last_error        TEXT,
  quarantine_reason TEXT,
  accepted_at       TEXT,
  receipt           TEXT,
  CHECK (state = 'accepted' OR body IS NOT NULL)
);
CREATE INDEX IF NOT EXISTS uplink_batches_state ON uplink_batches (state, batch_no);

-- One row per saved sample or event of a bound deployment, written in the transaction that saved
-- it. Unbatched while batch_id is NULL; deleted once its batch is accepted. History stays in
-- samples and events.
CREATE TABLE IF NOT EXISTS uplink_outbox (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  device_id     TEXT NOT NULL,
  deployment_id TEXT NOT NULL,
  sample_row    INTEGER UNIQUE REFERENCES samples (id),
  event_row     INTEGER UNIQUE REFERENCES events (id),
  batch_id      TEXT REFERENCES uplink_batches (batch_id),
  CHECK ((sample_row IS NULL) != (event_row IS NULL))
);
CREATE INDEX IF NOT EXISTS uplink_outbox_unbatched
  ON uplink_outbox (device_id, deployment_id, id) WHERE batch_id IS NULL;
CREATE INDEX IF NOT EXISTS uplink_outbox_batch ON uplink_outbox (batch_id);
"""

# Version 3: heartbeat, desired configuration and backfill (docs/track-a/system-design.md, "在線狀態與期望配置").
# A record keeps the deployment it was bound to when saved, because a backfill must resend it under that
# deployment after its queue row is gone; rows delivered before this version have none and are not resent.
_HEARTBEAT_STEPS = (
    "ALTER TABLE samples ADD COLUMN deployment_id TEXT",
    "ALTER TABLE events ADD COLUMN deployment_id TEXT",
    "UPDATE samples SET deployment_id = (SELECT o.deployment_id FROM uplink_outbox o WHERE o.sample_row = samples.id)",
    "UPDATE events SET deployment_id = (SELECT o.deployment_id FROM uplink_outbox o WHERE o.event_row = events.id)",
    "ALTER TABLE uplink_batches ADD COLUMN backfill_request_id INTEGER",
    """
    -- The configuration this Pi runs, one row. NULL version until the cloud's first answer is applied;
    -- error_* is the newest version it refused, reported until another version is applied.
    CREATE TABLE edge_config (
      id             INTEGER PRIMARY KEY CHECK (id = 1),
      config_version TEXT,
      settings       TEXT,
      applied_at     TEXT,
      phase_s        INTEGER,
      error_version  TEXT,
      error_reason   TEXT
    )
    """,
    "INSERT INTO edge_config (id) VALUES (1)",
    """
    -- One row per backfill request the cloud handed over (its id is the key, so a request is taken once).
    -- The cursors say how far its records were put in batches; `resent` counts them.
    CREATE TABLE backfill_jobs (
      request_id    INTEGER PRIMARY KEY,
      device_id     TEXT NOT NULL,
      stream_id     TEXT NOT NULL,
      from_seq      INTEGER NOT NULL,
      to_seq        INTEGER NOT NULL,
      sample_cursor INTEGER NOT NULL,
      event_cursor  INTEGER NOT NULL DEFAULT 0,
      frozen_all    INTEGER NOT NULL DEFAULT 0,
      resent        INTEGER NOT NULL DEFAULT 0,
      state         TEXT NOT NULL CHECK (state IN ('queued', 'done', 'failed', 'cancelled'))
    )
    """,
    "CREATE INDEX uplink_batches_backfill ON uplink_batches (backfill_request_id) WHERE backfill_request_id IS NOT NULL",
)


# Version 4: old collectors still queue the deployment even when they omit it from the history row.
_DEPLOYMENT_STEPS = (
    """
    CREATE TRIGGER bind_outbox_deployment AFTER INSERT ON uplink_outbox
    BEGIN
      UPDATE samples SET deployment_id = NEW.deployment_id WHERE id = NEW.sample_row AND deployment_id IS NULL;
      UPDATE events SET deployment_id = NEW.deployment_id WHERE id = NEW.event_row AND deployment_id IS NULL;
    END
    """,
    "UPDATE samples SET deployment_id = (SELECT o.deployment_id FROM uplink_outbox o WHERE o.sample_row = samples.id)"
    " WHERE deployment_id IS NULL AND id IN (SELECT sample_row FROM uplink_outbox WHERE sample_row IS NOT NULL)",
    "UPDATE events SET deployment_id = (SELECT o.deployment_id FROM uplink_outbox o WHERE o.event_row = events.id)"
    " WHERE deployment_id IS NULL AND id IN (SELECT event_row FROM uplink_outbox WHERE event_row IS NOT NULL)",
    "ALTER TABLE backfill_jobs ADD COLUMN deployment_id TEXT",
    # Legacy jobs had no deployment scope. Pending resends are rebuilt; terminal batches stay for inspection.
    "DELETE FROM backfill_jobs",
    "DELETE FROM uplink_batches WHERE backfill_request_id IS NOT NULL AND state = 'pending'",
    "UPDATE uplink_batches SET backfill_request_id = NULL WHERE backfill_request_id IS NOT NULL",
)

# Version 5: dust and MQ-7 carbon monoxide (firmware 0.4.0). Rows saved before it keep NULL value and
# NULL quality, meaning "this line did not carry the metric"; a reported null is stored as quality 'missing'.
_DUST_CO_STEPS = (
    "ALTER TABLE samples ADD COLUMN dust_raw INTEGER",
    "ALTER TABLE samples ADD COLUMN dust_quality TEXT",
    "ALTER TABLE samples ADD COLUMN co_raw INTEGER",
    "ALTER TABLE samples ADD COLUMN co_quality TEXT",
)

# Version 6: sound level (firmware 0.5.0 with a MAX9814, 0.5.1 with a MAX4466), an RMS count per window. Same NULL/NULL rule as version 5.
_SOUND_STEPS = (
    "ALTER TABLE samples ADD COLUMN sound_raw INTEGER",
    "ALTER TABLE samples ADD COLUMN sound_quality TEXT",
)


def _statements(script: str) -> Iterator[str]:
    """Split the schema SQL without executescript(), which commits an open transaction."""
    statement = ""
    for line in script.splitlines(keepends=True):
        statement += line
        if sqlite3.complete_statement(statement):
            yield statement
            statement = ""


def _migration_steps(version: int) -> Iterator[str]:
    if version < 1:
        yield from _statements(_SCHEMA)
    if version < 2:
        yield from _statements(_UPLINK_SCHEMA)
    if version < 3:
        yield from _HEARTBEAT_STEPS
    if version < 4:
        yield from _DEPLOYMENT_STEPS
    if version < 5:
        yield from _DUST_CO_STEPS
    if version < 6:
        yield from _SOUND_STEPS


def _enable_wal(conn: sqlite3.Connection) -> None:
    # During the initial switch to WAL, SQLite can report BUSY without invoking its busy handler.
    deadline = time.monotonic() + _OPEN_TIMEOUT_S
    while True:
        try:
            conn.execute("PRAGMA journal_mode = WAL").fetchone()
            return
        except sqlite3.OperationalError as error:
            if error.sqlite_errorcode != sqlite3.SQLITE_BUSY or time.monotonic() >= deadline:
                raise
            time.sleep(_WAL_RETRY_S)


@dataclass(frozen=True)
class Receipt:
    """When and on which clock a line reached the Pi."""

    at: str | None  # UTC text, None while the clock is not trusted
    time_quality: str  # "synced" | "unsynced"
    boot_id: str
    mono_ms: int


class Store:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    @classmethod
    def open(cls, path: Path) -> Store:
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(path, isolation_level=None, timeout=_OPEN_TIMEOUT_S)
        store = cls(conn)
        try:
            conn.row_factory = sqlite3.Row
            _enable_wal(conn)
            # FULL: a commit is on disk before it is reported as saved.
            conn.execute("PRAGMA synchronous = FULL")
            conn.execute("PRAGMA foreign_keys = ON")
            if conn.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
                store._migrate(path)
        except BaseException:
            store.close()
            raise
        return store

    def _migrate(self, path: Path) -> None:
        with self.transaction():
            # Another process may have finished the migration while this one waited for the lock.
            version = self.conn.execute("PRAGMA user_version").fetchone()[0]
            if version == SCHEMA_VERSION:
                return
            if not 0 <= version < SCHEMA_VERSION:
                raise RuntimeError(f"{path} has schema version {version}; this build expects {SCHEMA_VERSION}")
            for statement in _migration_steps(version):
                self.conn.execute(statement)
            self.conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    def close(self) -> None:
        self.conn.close()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.conn.execute("COMMIT")
        except BaseException:
            if self.conn.in_transaction:
                self.conn.execute("ROLLBACK")
            raise

    def insert_raw_line(
        self,
        device_id: str,
        stream_id: str | None,
        raw: bytes,
        status: str,
        reject_reason: str | None,
        receipt: Receipt,
    ) -> int:
        cur = self.conn.execute(
            "INSERT INTO raw_lines (device_id, stream_id, raw, status, reject_reason,"
            " edge_received_at, time_quality, boot_id, mono_ms) VALUES (?,?,?,?,?,?,?,?,?)",
            (
                device_id,
                stream_id,
                raw,
                status,
                reject_reason,
                receipt.at,
                receipt.time_quality,
                receipt.boot_id,
                receipt.mono_ms,
            ),
        )
        return int(cur.lastrowid)

    def next_stream_no(self, device_id: str) -> int:
        row = self.conn.execute(
            "SELECT COALESCE(MAX(stream_no), 0) + 1 FROM streams WHERE device_id = ?", (device_id,)
        ).fetchone()
        return int(row[0])

    def insert_stream(
        self,
        device_id: str,
        stream_no: int,
        open_reason: str,
        receipt: Receipt,
        *,
        firmware_version: str | None,
        sensor_revision: str | None,
        interval_ms: int | None,
        config_version: str | None,
        origin: str,
        port: str,
    ) -> str:
        stream_id = f"serial-{stream_no:03d}"
        self.conn.execute(
            "INSERT INTO streams (device_id, stream_no, stream_id, open_reason, opened_at,"
            " time_quality, boot_id, mono_ms, firmware_version, sensor_revision, interval_ms,"
            " config_version, origin, port) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                device_id,
                stream_no,
                stream_id,
                open_reason,
                receipt.at,
                receipt.time_quality,
                receipt.boot_id,
                receipt.mono_ms,
                firmware_version,
                sensor_revision,
                interval_ms,
                config_version,
                origin,
                port,
            ),
        )
        return stream_id

    def insert_sample(
        self,
        device_id: str,
        stream_id: str,
        sample: Sample,
        receipt: Receipt,
        *,
        firmware_version: str | None,
        sensor_revision: str | None,
        config_version: str | None,
        raw_line_id: int,
        deployment_id: str | None = None,
    ) -> None:
        cur = self.conn.execute(
            "INSERT INTO samples (device_id, stream_id, seq, uptime_ms, temp_c, temp_quality,"
            " rh_pct, rh_quality, light_raw, light_quality, edge_received_at, time_quality,"
            " boot_id, mono_ms, firmware_version, sensor_revision, config_version, raw_line_id, deployment_id,"
            " dust_raw, dust_quality, co_raw, co_quality, sound_raw, sound_quality)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                device_id,
                stream_id,
                sample.seq,
                sample.uptime_ms,
                sample.temp_c.value,
                sample.temp_c.quality,
                sample.rh_pct.value,
                sample.rh_pct.quality,
                sample.light_raw.value,
                sample.light_raw.quality,
                receipt.at,
                receipt.time_quality,
                receipt.boot_id,
                receipt.mono_ms,
                firmware_version,
                sensor_revision,
                config_version,
                raw_line_id,
                deployment_id,
                sample.dust_raw.value,
                sample.dust_raw.quality,
                sample.co_raw.value,
                sample.co_raw.quality,
                sample.sound_raw.value,
                sample.sound_raw.quality,
            ),
        )
        # Same transaction as the sample: either both are saved or neither is. A record that was
        # never bound to a deployment gets no row and stays local.
        if deployment_id is not None:
            self.conn.execute(
                "INSERT INTO uplink_outbox (device_id, deployment_id, sample_row) VALUES (?,?,?)",
                (device_id, deployment_id, cur.lastrowid),
            )

    def insert_event(
        self,
        device_id: str,
        event_type: str,
        stream_id: str | None,
        receipt: Receipt,
        detail: dict[str, Any],
        *,
        deployment_id: str | None = None,
    ) -> None:
        # after_sample_id orders the event against samples without needing a trusted clock.
        cur = self.conn.execute(
            "INSERT INTO events (device_id, event_type, stream_id, after_sample_id, observed_at,"
            " time_quality, boot_id, mono_ms, detail, deployment_id)"
            " VALUES (?,?,?, (SELECT COALESCE(MAX(id), 0) FROM samples WHERE device_id = ?),"
            " ?,?,?,?,?,?)",
            (
                device_id,
                event_type,
                stream_id,
                device_id,
                receipt.at,
                receipt.time_quality,
                receipt.boot_id,
                receipt.mono_ms,
                json.dumps(detail, sort_keys=True),
                deployment_id,
            ),
        )
        if deployment_id is not None:
            self.conn.execute(
                "INSERT INTO uplink_outbox (device_id, deployment_id, event_row) VALUES (?,?,?)",
                (device_id, deployment_id, cur.lastrowid),
            )

    def last_lifecycle_event(self, device_id: str) -> str | None:
        row = self.conn.execute(
            "SELECT event_type FROM events WHERE device_id = ?"
            " AND event_type IN ('collector_start', 'collector_stop') ORDER BY id DESC LIMIT 1",
            (device_id,),
        ).fetchone()
        return None if row is None else str(row[0])

    def upsert_state(self, device_id: str, **fields: Any) -> None:
        columns = ["device_id", *fields]
        placeholders = ",".join("?" for _ in columns)
        updates = ",".join(f"{name}=excluded.{name}" for name in fields)
        self.conn.execute(
            f"INSERT INTO collector_state ({','.join(columns)}) VALUES ({placeholders})"
            f" ON CONFLICT(device_id) DO UPDATE SET {updates}",
            (device_id, *fields.values()),
        )


def open_readonly(path: Path) -> sqlite3.Connection:
    """Connection for the web process: it cannot change collected data."""
    # as_uri() percent-encodes characters such as "#" and "?" that would otherwise end the path.
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    return conn
