"""Sends frozen batches to the cloud and acts on the answer (docs/track-a/system-design.md, "交付確認與失敗").

| answer                                   | action                                                    |
|------------------------------------------|-----------------------------------------------------------|
| 200 accepted, receipt matches the batch  | clear the batch's queue rows (history stays)              |
| 200 with a receipt that does not match   | quarantine: the cloud may hold other bytes                |
| 409, 403, 413, 422 and any other 4xx     | quarantine; never retried, never renumbered               |
| 429, 5xx, timeout, connection failure    | keep the batch; send the same bytes again after a backoff |

`Retry-After` is honoured, with jitter. A batch still unaccepted 7 days after creation is quarantined.

Over https the uplink presents the client certificate that `enroll` obtained (identity.py) and trusts only the
project CA. A handshake the cloud refuses (unknown CA, expired certificate) arrives here as a connection
failure, so those batches are kept and retried, never quarantined. Half way through the certificate's life
the uplink asks for a new one, before it sends the backlog, and uses it from the next request on. A renewal
that fails, whatever the cause, is logged and tried again 10 minutes later; it never stops the uploads.
"""

from __future__ import annotations

import http.client
import json
import logging
import math
import random
import sqlite3
import ssl
import threading
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC

from . import backfill, edgeconfig, identity, outbox
from .clock import Clock, SystemClock
from .config import Settings
from .httpclient import NoRedirect
from .outbox import PendingBatch
from .store import Store

log = logging.getLogger(__name__)

BATCH_PATH = "/v1/telemetry/batches"
REQUEST_TIMEOUT_S = 10.0
MAX_BACKOFF_S = 300.0
# A longer Retry-After is clamped, so a bad header cannot park the uplink; it also keeps the
# 7-day expiry check within an hour of the deadline.
MAX_RETRY_AFTER_S = 3600.0
# 2 ** 10 s is already past MAX_BACKOFF_S; the cap keeps the exponent from overflowing a float.
MAX_BACKOFF_EXPONENT = 10
# After a failed renewal the next attempt waits this long: every attempt costs the cloud a signed certificate.
RENEW_RETRY_S = 600.0
RENEW_POLL_S = 600.0


@dataclass(frozen=True)
class Response:
    status: int
    body: dict[str, object]
    retry_after: float | None = None


Post = Callable[[str, bytes], Response]


_opener = urllib.request.build_opener(NoRedirect)


def _json_object(raw: bytes) -> dict[str, object]:
    """The reply as an object; anything else (`null`, a list) is {} and so fails the receipt check."""
    parsed = json.loads(raw or b"{}")
    return parsed if isinstance(parsed, dict) else {}


def post_batch(base_url: str, body: bytes, context: ssl.SSLContext | None = None) -> Response:
    """One attempt to deliver a batch; see `post_json`."""
    return post_json(base_url, BATCH_PATH, body, context)


def post_json(base_url: str, path: str, body: bytes, context: ssl.SSLContext | None = None) -> Response:
    """One attempt. Timeouts, connection failures and responses cut off mid-way raise OSError:
    the cloud may have committed, and only sending the same bytes again settles that.

    `context` is the TLS context with the client certificate, for an https URL."""
    request = urllib.request.Request(
        base_url.rstrip("/") + path, data=body, headers={"Content-Type": "application/json"}, method="POST"
    )
    opener = _opener if context is None else urllib.request.build_opener(NoRedirect, urllib.request.HTTPSHandler(context=context))
    try:
        with opener.open(request, timeout=REQUEST_TIMEOUT_S) as reply:
            try:
                return Response(reply.status, _json_object(reply.read()))
            except (http.client.HTTPException, ValueError) as error:
                raise ConnectionError(f"response body incomplete or unreadable: {error!r}") from error
    except urllib.error.HTTPError as error:
        try:
            parsed = _json_object(error.read())
        except (http.client.HTTPException, ValueError):
            parsed = {}  # the status already says what to do; the body only explains
        return Response(error.code, parsed, _retry_after(error.headers.get("Retry-After")))
    except http.client.HTTPException as error:  # e.g. the status line itself was cut off
        raise ConnectionError(f"response incomplete: {error!r}") from error


def _retry_after(header: str | None) -> float | None:
    try:
        seconds = float(header) if header else None
    except ValueError:
        return None  # an HTTP date: fall back to the backoff
    return max(0.0, seconds) if seconds is not None and math.isfinite(seconds) else None


class Uplink:
    def __init__(
        self,
        store: Store,
        settings: Settings,
        clock: Clock,
        *,
        post: Post | None = None,
        renew_via: Callable[[ssl.SSLContext], identity.Send] | None = None,
        jitter: Callable[[], float] = random.random,
    ) -> None:
        if not settings.cloud_url:
            raise ValueError("a cloud URL is required (--cloud-url or TELEHEALTH_CLOUD_URL)")
        self.store = store
        self.settings = settings
        self.clock = clock
        # With https the identity must exist now: fail at start-up, not as a quarantined batch.
        self._tls = identity.ClientTls(settings.identity_dir) if urllib.parse.urlsplit(settings.cloud_url).scheme == "https" else None
        self._post = post or (lambda url, body: post_batch(url, body, self._tls.context() if self._tls else None))
        self._renew_via = renew_via or (lambda context: identity.https_sender(settings.cloud_url or "", context))
        self._jitter = jitter
        self._failures = 0
        self._retry_at_ms = 0
        self._renew_retry_at_ms = 0

    def run_once(self, stop: threading.Event | None = None) -> None:
        """Freeze first, always: batching does not wait for the connection to come back. A freeze
        that fails (a full disk, say) does not hold back batches that are already frozen: sending
        them is what frees the space."""
        applied = edgeconfig.read(self.store.conn)
        period_s = applied.batch_period_s(self.settings.batch_interval_s)
        # The cloud's backfill budget is per minute; a cycle may spend its share of it.
        budget = max(1, int(applied.backfill_records_per_min() * period_s / 60))
        try:
            outbox.freeze_due(self.store, self.clock, self.settings.batch_max_records)
            backfill.freeze_due(self.store, self.clock, budget, self.settings.batch_max_records)
        except sqlite3.Error:
            log.exception("freezing failed; batches already frozen are still sent")
        if self.clock.mono_ms() >= self._retry_at_ms:
            self._deliver(stop, budget)
        try:
            backfill.settle(self.store)
        except sqlite3.Error:
            log.exception("could not settle the backfill jobs; they are looked at again next cycle")

    def renew_certificate_if_due(self) -> float:
        """Check the certificate, renewing at half-life, and return seconds until the next check."""
        retry_wait_s = (self._renew_retry_at_ms - self.clock.mono_ms()) / 1000
        if retry_wait_s > 0:
            return retry_wait_s
        if self._tls is None or not self.clock.synced():
            return RENEW_POLL_S
        try:
            validity = identity.read_validity(self.settings.identity_dir)
            now = self.clock.now()
            if validity.expired(now):
                log.error("the client certificate expired at %s; pair this Pi again with `telehealth-edge enroll`", validity.not_after)
                return RENEW_POLL_S
            if validity.renewal_due(now):
                validity = identity.renew(self.settings.identity_dir, self._renew_via(self._tls.context()))
                log.info("client certificate renewed; valid until %s", validity.not_after)
                now = self.clock.now()
            until_midpoint_s = (validity.midpoint - now).total_seconds()
            return min(until_midpoint_s, RENEW_POLL_S) if until_midpoint_s > 0 else RENEW_POLL_S
        except (identity.IdentityError, OSError, UnicodeError) as error:
            self._renew_retry_at_ms = self.clock.mono_ms() + int(RENEW_RETRY_S * 1000)
            log.warning("client certificate not renewed, next try in %.0f s: %s", RENEW_RETRY_S, error)
            return RENEW_RETRY_S

    def _deliver(self, stop: threading.Event | None, backfill_budget: int) -> None:
        after = 0
        # One batch body in memory at a time; a long outage can leave a large backlog.
        while not (stop and stop.is_set()) and (batch := outbox.next_pending(self.store, after)) is not None:
            after = batch.batch_no
            if self.clock.synced() and self.clock.now().astimezone(UTC) - batch.created > outbox.RETRY_WINDOW:
                self._quarantine(batch, "retry_window_expired", None, f"created {batch.batch_created_at}")
                continue
            if batch.backfill_request_id is not None:
                if backfill_budget <= 0:
                    continue  # A deferred resend cannot hold live batches behind it.
                backfill_budget -= batch.record_count
            try:
                response = self._post(self.settings.cloud_url, batch.body)
            except OSError as error:
                outbox.record_attempt(self.store, batch.batch_id, None, repr(error))
                self._back_off(None)
                return
            if response.status == 200:
                problem = _receipt_problem(response.body, batch)
                if problem:
                    self._quarantine(batch, "receipt_mismatch", 200, problem)
                    continue
                outbox.mark_accepted(self.store, batch.batch_id, response.body)
                self._failures = 0
                continue
            reason = str(response.body.get("reason") or f"http_{response.status}")
            if _is_transient(response.status):
                outbox.record_attempt(self.store, batch.batch_id, response.status, reason)
                self._back_off(response.retry_after)
                return
            self._quarantine(batch, reason, response.status, json.dumps(response.body, sort_keys=True))

    def _quarantine(self, batch: PendingBatch, reason: str, status: int | None, detail: str) -> None:
        log.error("batch %s quarantined: %s (%s)", batch.batch_id, reason, detail)
        outbox.quarantine(self.store, batch.batch_id, reason, status, detail)

    def _back_off(self, retry_after: float | None) -> None:
        self._failures += 1
        wait = (
            min(retry_after, MAX_RETRY_AFTER_S)
            if retry_after
            else min(2.0 ** min(self._failures - 1, MAX_BACKOFF_EXPONENT), MAX_BACKOFF_S)
        )
        self._retry_at_ms = self.clock.mono_ms() + int(wait * (1.0 + self._jitter()) * 1000)
        log.warning("cloud did not accept the batch; the same bytes are sent again in about %.0f s", wait)


def _is_transient(status: int) -> bool:
    """Answers that say nothing about the batch itself: busy or failing, or an endpoint that
    redirects (the bytes never reached Ingest). The batch stays pending."""
    return status == 429 or status >= 500 or 300 <= status < 400


def _receipt_problem(receipt: dict[str, object], batch: PendingBatch) -> str | None:
    """Why a 200 cannot be taken as acceptance of exactly this batch, or None."""
    expected = {
        "status": "accepted",
        "device_id": batch.device_id,
        "deployment_id": batch.deployment_id,
        "batch_id": batch.batch_id,
        "batch_digest": batch.digest,
        "record_count": batch.record_count,
    }
    wrong = [f"{key}={receipt.get(key)!r}" for key, value in expected.items() if receipt.get(key) != value]
    if not isinstance(receipt.get("accepted_at"), str):  # stored as the acceptance time
        wrong.append(f"accepted_at={receipt.get('accepted_at')!r}")
    return "receipt differs: " + ", ".join(wrong) if wrong else None


def next_wait_s(store: Store, settings: Settings, clock: Clock) -> float:
    """Until the next cycle: the configured batch period, aimed at this Pi's phase once the clock is trusted."""
    applied = edgeconfig.read(store.conn)
    return edgeconfig.next_delay(applied.batch_period_s(settings.batch_interval_s), applied.phase_s, clock.now(), clock.synced())


def run_uplink(
    settings: Settings,
    stop: threading.Event,
    *,
    clock: Clock | None = None,
    post: Post | None = None,
) -> None:
    clock = clock or SystemClock(settings.clock_mode)
    store = Store.open(settings.db_path)
    try:
        uplink = Uplink(store, settings, clock, post=post)
        batch_at_ms = renewal_at_ms = clock.mono_ms()
        while not stop.is_set():
            if clock.mono_ms() >= renewal_at_ms:
                # A due renewal goes first so a backlog cannot use up the certificate's remaining life.
                delay_s = uplink.renew_certificate_if_due()
                renewal_at_ms = clock.mono_ms() + math.ceil(delay_s * 1000)
            if stop.is_set():
                break
            if clock.mono_ms() >= batch_at_ms:
                try:
                    uplink.run_once(stop)
                except sqlite3.Error:
                    log.exception("uplink step failed; the queue is unchanged and is tried again")
                delay_s = next_wait_s(store, settings, clock)
                batch_at_ms = clock.mono_ms() + math.ceil(delay_s * 1000)
            stop.wait(max(0, min(batch_at_ms, renewal_at_ms) - clock.mono_ms()) / 1000)
    finally:
        store.close()
