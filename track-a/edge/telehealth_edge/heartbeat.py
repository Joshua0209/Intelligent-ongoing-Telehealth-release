"""The Pi's heartbeat to the cloud (docs/track-a/system-design.md, "在線狀態與期望配置").

Each beat sends what this Pi observes now and receives what the cloud wants it to do:

- the configuration to run: applied here if it is new and valid, otherwise refused and reported (edgeconfig.py);
- the backfill requests to work on: taken as jobs for the uplink (backfill.py).

It is a process of its own, with its own connection and TLS context, and it never waits for the uplink: a telemetry
backlog, a backed-off batch or a stuck upload does not delay a beat. It talks to the uplink only through the
database. A beat is not queued: when the cloud cannot be reached, the next beat is a fresh observation.

The Pi is online whenever beats arrive; that says nothing about the UNO. `link_state` is what the collector last
saw of the USB port, and is `unknown` when the collector itself is not running.
"""

from __future__ import annotations

import json
import logging
import random
import sqlite3
import ssl
import threading
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from importlib import metadata

from . import backfill, edgeconfig, identity
from .backfill import Request
from .clock import Clock, SystemClock, format_utc
from .config import Settings
from .store import Store
from .uplink import Response, post_json

log = logging.getLogger(__name__)

SCHEMA = "envhealth.heartbeat.v1"
# The collector counts as gone after this many of its own heartbeat intervals without one.
COLLECTOR_MISSED_HEARTBEATS = 3
HEARTBEAT_PATH = "/v1/heartbeat"
# Report recent streams only. This lookback is separate from the grace period for selecting backfill records.
BACKFILL_WINDOW = timedelta(days=7)
MAX_STREAMS = 32
MAX_PENDING_BATCHES = 2**31 - 1  # The cloud stores this count in a signed 32-bit integer.
MAX_BACKOFF_S = 300.0
MAX_BACKOFF_EXPONENT = 10
MAX_RETRY_AFTER_S = 3600.0
_LINK_STATES = {"attached": "attached", "detached": "disconnected"}

Post = Callable[[str, bytes], Response]


class AnswerError(ValueError):
    """The cloud answered 200 with something this Pi cannot use."""


@dataclass(frozen=True)
class Answer:
    config_version: str
    settings: object
    phase_s: int | None
    requests: list[Request]


def _version() -> str:
    try:
        return metadata.version("telehealth-edge")
    except metadata.PackageNotFoundError:
        return "unknown"


def _utc_seconds(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def build_snapshot(store: Store, settings: Settings, clock: Clock) -> bytes:
    """What this Pi observes, as one consistent read of the database."""
    conn = store.conn
    now = clock.now()
    synced = clock.synced()
    conn.execute("BEGIN")  # a snapshot read: the counts and the queue below describe the same moment
    try:
        applied = edgeconfig.read(conn)
        pending = conn.execute(
            "SELECT COUNT(*), MIN(batch_created_at) FROM uplink_batches WHERE state = 'pending'"
        ).fetchone()
        devices = _devices(store, settings, clock, synced)
        jobs = backfill.progress(store)
    finally:
        conn.execute("COMMIT")
    # An earlier build may have saved values that the cloud can no longer accept.
    limit = edgeconfig.HEARTBEAT_TEXT_LIMIT
    version = applied.config_version
    error = None if applied.error_version is None else {
        "config_version": applied.error_version[:limit] or "<empty>",
        "reason": applied.error_reason[:limit],
    }
    document = {
        "schema": SCHEMA,
        "sent_at": _utc_seconds(now),
        "clock_synced": synced,
        "edge_version": _version(),
        "applied_config_version": version if version and len(version) <= limit else None,
        "config_error": error,
        "certificate_not_after": _certificate_not_after(settings),
        "pending_batches": min(pending[0], MAX_PENDING_BATCHES),
        "oldest_pending_at": pending[1],
        "devices": devices,
        "backfill": jobs,
    }
    return json.dumps(document, sort_keys=True, separators=(",", ":")).encode()


def _devices(store: Store, settings: Settings, clock: Clock, synced: bool) -> list[dict[str, object]]:
    if settings.deployment_id is None:  # nothing is bound to a deployment: there is nothing to say to the cloud
        return []
    conn = store.conn
    device_id = settings.device_id
    link_state, observed_at = _link(store, settings, clock, synced)
    last_received = conn.execute("SELECT MAX(edge_received_at) FROM samples WHERE device_id = ?", (device_id,)).fetchone()[0]
    stream = conn.execute(
        "SELECT firmware_version, sensor_revision FROM streams WHERE device_id = ? ORDER BY stream_no DESC LIMIT 1", (device_id,)
    ).fetchone()
    # `delivered` counts samples whose queue row is gone, that is, the ones the cloud accepted. Counting what is
    # saved would show every batch in flight as a gap.
    cutoff = format_utc(clock.now() - BACKFILL_WINDOW) if synced else None
    streams = conn.execute(
        "SELECT s.stream_id, MIN(s.seq) AS first_seq, MAX(s.seq) AS last_seq,"
        "       SUM(CASE WHEN o.id IS NULL THEN 1 ELSE 0 END) AS delivered,"
        "       SUM(CASE WHEN o.id IS NULL AND s.edge_received_at IS NULL THEN 1 ELSE 0 END) AS untimed"
        "  FROM samples s LEFT JOIN uplink_outbox o ON o.sample_row = s.id"
        " WHERE s.device_id = ? AND s.deployment_id = ?"
        "   AND s.stream_id IN (SELECT stream_id FROM streams WHERE device_id = ? ORDER BY stream_no DESC LIMIT ?)"
        " GROUP BY s.stream_id"
        " HAVING ? IS NULL OR MAX(s.edge_received_at) IS NULL OR MAX(s.edge_received_at) >= ?"
        " ORDER BY MAX(s.id) DESC",
        (device_id, settings.deployment_id, device_id, MAX_STREAMS, cutoff, cutoff),
    ).fetchall()
    return [
        {
            "device_id": device_id,
            "deployment_id": settings.deployment_id,
            "link_state": link_state,
            "observed_at": observed_at,
            "last_received_at": last_received,
            "firmware_version": stream["firmware_version"] if stream else None,
            "sensor_revision": stream["sensor_revision"] if stream else None,
            "streams": [
                {
                    "stream_id": row["stream_id"],
                    "first_seq": row["first_seq"],
                    "last_seq": row["last_seq"],
                    "delivered_count": row["delivered"],
                    "untimed_count": row["untimed"],
                }
                for row in streams
            ],
        }
    ]


def _link(store: Store, settings: Settings, clock: Clock, synced: bool) -> tuple[str, str | None]:
    """The USB state the collector last observed, and when; unknown when the collector is not alive."""
    state = store.conn.execute("SELECT * FROM collector_state WHERE device_id = ?", (settings.device_id,)).fetchone()
    if state is None or state["boot_id"] != clock.boot_id or not state["running"]:
        return "unknown", None
    now_mono = clock.mono_ms()
    if (now_mono - state["heartbeat_mono_ms"]) / 1000 > COLLECTOR_MISSED_HEARTBEATS * state["heartbeat_interval_s"]:
        return "unknown", None
    observed_at = None
    if synced and state["usb_observed_mono_ms"] is not None:
        observed_at = _utc_seconds(clock.now() - timedelta(milliseconds=now_mono - state["usb_observed_mono_ms"]))
    return _LINK_STATES.get(state["usb_state"], "unknown"), observed_at


def _certificate_not_after(settings: Settings) -> str | None:
    try:
        return _utc_seconds(identity.read_validity(settings.identity_dir).not_after)
    except identity.IdentityError:
        return None  # plain http in a test, or not enrolled: the TLS context says so when it matters


def parse_answer(body: dict[str, object]) -> Answer:
    """The cloud's answer as this Pi will use it. Anything that is not what the contract says is `AnswerError`."""
    try:
        if body.get("status") != "ok":
            raise AnswerError(f"status is {body.get('status')!r}")
        config = body["config"]
        version = config["config_version"]
        if not isinstance(version, str) or not version:
            raise AnswerError("config_version must be a non-empty string")
        phase = body.get("report_phase_s")
        if phase is not None and (isinstance(phase, bool) or not isinstance(phase, int) or phase < 0):
            raise AnswerError("report_phase_s must be a non-negative integer")
        requests = [
            Request(*_request_fields(entry)) for entry in _list(body.get("backfill", []), "backfill")
        ]
        return Answer(version, config["settings"], phase, requests)
    except (KeyError, TypeError) as error:
        raise AnswerError(f"unexpected answer: {error!r}") from error


def _list(value: object, name: str) -> list:
    if not isinstance(value, list):
        raise AnswerError(f"{name} must be a list")
    return value


def _request_fields(entry: dict[str, object]) -> tuple[int, str, str, str, int, int]:
    request_id, first, last = entry["request_id"], entry["from_seq"], entry["to_seq"]
    device, deployment, stream = entry["device_id"], entry["deployment_id"], entry["stream_id"]
    if any(isinstance(n, bool) or not isinstance(n, int) for n in (request_id, first, last)) or not all(
        isinstance(text, str) and text for text in (device, deployment, stream)
    ):
        raise AnswerError(f"malformed backfill request: {entry!r}")
    if last < first:
        raise AnswerError(f"backfill range runs backwards: {entry!r}")
    return request_id, device, deployment, stream, first, last  # type: ignore[return-value]


class Heartbeat:
    def __init__(
        self,
        store: Store,
        settings: Settings,
        clock: Clock,
        *,
        post: Post | None = None,
        jitter: Callable[[], float] = random.random,
    ) -> None:
        if not settings.cloud_url:
            raise ValueError("a cloud URL is required (--cloud-url or TELEHEALTH_CLOUD_URL)")
        self.store = store
        self.settings = settings
        self.clock = clock
        # With https the identity must exist now: fail at start-up, not as an endless series of refused beats.
        self._tls = identity.ClientTls(settings.identity_dir) if urllib.parse.urlsplit(settings.cloud_url).scheme == "https" else None
        self._post = post or (lambda path, body: post_json(settings.cloud_url or "", path, body, self._context()))
        self._jitter = jitter
        self._failures = 0

    def _context(self) -> ssl.SSLContext | None:
        return self._tls.context() if self._tls else None  # rebuilt when the uplink renews the certificate

    def run_once(self) -> float:
        """Send one beat and act on the answer. Returns the seconds to wait before the next."""
        try:
            body = build_snapshot(self.store, self.settings, self.clock)
        except sqlite3.Error:
            log.exception("could not read the database for a heartbeat; trying again")
            return self._back_off(None)
        try:
            response = self._post(HEARTBEAT_PATH, body)
        except OSError as error:
            log.warning("heartbeat not delivered: %r", error)
            return self._back_off(None)
        if response.status != 200:
            reason = response.body.get("reason") or f"http_{response.status}"
            log.log(logging.WARNING if _is_transient(response.status) else logging.ERROR, "heartbeat refused: %s %s", response.status, reason)
            return self._back_off(response.retry_after)
        try:
            answer = parse_answer(response.body)
        except AnswerError as error:
            log.error("heartbeat answer ignored: %s", error)
            return self._back_off(None)
        try:
            self._act_on(answer)
            applied = edgeconfig.read(self.store.conn)
        except sqlite3.Error:
            log.exception("could not store the cloud's answer; it is sent again with the next heartbeat")
            return self._back_off(None)
        self._failures = 0
        return edgeconfig.next_delay(
            applied.heartbeat_period_s(self.settings.heartbeat_interval_s), applied.phase_s, self.clock.now(), self.clock.synced()
        )

    def _act_on(self, answer: Answer) -> None:
        if edgeconfig.consider(self.store, answer.config_version, answer.settings, answer.phase_s, self.clock.now()):
            log.debug("configuration %s is in force", answer.config_version)
        else:
            applied = edgeconfig.read(self.store.conn)
            log.error("configuration %s refused: %s", applied.error_version, applied.error_reason)
        backfill.register(self.store, answer.requests)

    def _back_off(self, retry_after: float | None) -> float:
        self._failures += 1
        wait = (
            min(retry_after, MAX_RETRY_AFTER_S)
            if retry_after
            else min(2.0 ** min(self._failures - 1, MAX_BACKOFF_EXPONENT), MAX_BACKOFF_S)
        )
        return wait * (1.0 + self._jitter())


def _is_transient(status: int) -> bool:
    return status == 429 or status >= 500 or 300 <= status < 400


def run_heartbeat(
    settings: Settings, stop: threading.Event, *, clock: Clock | None = None, post: Post | None = None
) -> None:
    clock = clock or SystemClock(settings.clock_mode)
    store = Store.open(settings.db_path)
    heartbeat = Heartbeat(store, settings, clock, post=post)
    try:
        while not stop.is_set():
            stop.wait(heartbeat.run_once())
    finally:
        store.close()
