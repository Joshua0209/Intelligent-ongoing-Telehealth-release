"""What a verified certificate may do (cloud-design.md section 3).

A request is authorised in two steps, so that nothing is read from a caller the registry does not know:

1. `Authorizer.grant_for`: the certificate serial must belong to an active reporter, the certificate
   must not be expired and its subject must name that reporter. Runs before the body is read.
2. `Grant.authorize_batch`: the batch's device and deployment must be assigned to that reporter, and
   every record's time must fall inside an assignment window. A backlog recorded under an assignment
   that has since ended is still accepted, for `backfill_window_s` after the assignment ended and no
   longer; a record of another period, or of another deployment, is not.

Registry answers are cached for a short time, counted from when the read began, not from when it returned:
a slow read cannot make an answer that predates a revocation live longer than the cache period. With the
control store unavailable, a cached answer is used until it expires, then the request is refused with
503: permissions are never relaxed to keep traffic flowing.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta

from psycopg_pool import ConnectionPool

from telehealth_cloud.batch import ParsedBatch, Rejection
from telehealth_cloud.config import Settings
from telehealth_cloud.identity import ClientCertificate

Window = tuple[datetime, datetime | None]  # [valid_from, valid_to)


@dataclass(frozen=True)
class Grant:
    reporter_id: str
    tenant_id: str
    status: str
    not_after: datetime
    windows: Mapping[tuple[str, str], tuple[Window, ...]]  # (device_id, deployment_id) -> assignment periods
    backfill_window: timedelta  # how long after an assignment ended its records are still accepted

    def authorize_batch(self, batch: ParsedBatch, now: datetime) -> None:
        """Raise 403 unless every record of the batch lies in an assignment of this reporter."""
        windows = self.windows.get((batch.device_id, batch.deployment_id))
        if not windows:
            raise Rejection(
                403, "not_assigned", f"device {batch.device_id!r} in deployment {batch.deployment_id!r} is not assigned to this reporter"
            )
        # A record without a Pi clock is timed by its first acceptance, which is now.
        times = [sample.edge_received_at or now for sample in batch.samples]
        times += [event.observed_at or now for event in batch.events]
        for moment in times:
            ends = [end for start, end in windows if start <= moment and (end is None or moment < end)]
            if not ends:
                raise Rejection(403, "outside_assignment", f"a record at {moment.isoformat()} is outside every assignment period")
            closed = [end for end in ends if end is not None and now - end >= self.backfill_window]  # not `end + window`: no overflow
            if len(closed) == len(ends):  # every assignment that covers the record has ended and its backlog window is over
                raise Rejection(
                    403,
                    "backfill_expired",
                    f"a record at {moment.isoformat()} belongs to an assignment that ended at {max(closed).isoformat()};"
                    f" its records are accepted for {self.backfill_window} after that",
                )


class Authorizer:
    def __init__(self, pool: ConnectionPool, settings: Settings, monotonic: Callable[[], float] = time.monotonic) -> None:
        self._pool = pool
        self._ttl_s = settings.auth_cache_ttl_s
        self._backfill_window = timedelta(seconds=settings.backfill_window_s)
        self._monotonic = monotonic
        self._lock = threading.Lock()
        self._cache: dict[str, tuple[float, Grant]] = {}  # serial -> (when its read began, answer)

    def grant_for(self, certificate: ClientCertificate, now: datetime) -> Grant:
        """The reporter behind a certificate, or `Rejection` 403. Database errors propagate (the caller says 503)."""
        grant = self._lookup(certificate.serial)
        if grant.status != "active":
            raise Rejection(403, "reporter_not_active", f"reporter {grant.reporter_id!r} is {grant.status}")
        if grant.not_after <= now:
            raise Rejection(403, "certificate_expired", f"certificate {certificate.serial} expired at {grant.not_after.isoformat()}")
        if certificate.common_name != grant.reporter_id:
            raise Rejection(403, "certificate_subject_mismatch", "the certificate subject does not name its reporter")
        return grant

    def _lookup(self, serial: str) -> Grant:
        read_began = self._monotonic()
        with self._lock:
            cached = self._cache.get(serial)
        if cached is not None and read_began - cached[0] < self._ttl_s:
            return cached[1]
        grant = self._load(serial)
        self._remember(serial, read_began, grant)
        return grant

    def _remember(self, serial: str, read_began: float, grant: Grant) -> None:
        """Cache an answer, aged from the moment its read began. The read saw the registry at some point after
        that, so its age is at most the time since it began. Aging it from the moment it returned would let a
        slow read that began before a revocation outlive the revocation by its own duration. A read that
        returns after a later one was stored is older: it must not replace the newer answer."""
        with self._lock:
            newest = self._cache.get(serial)
            if newest is None or newest[0] < read_began:
                self._cache[serial] = (read_began, grant)
            if len(self._cache) > 4096:  # unbounded growth is only possible with many certificates; drop the stale
                horizon = self._monotonic() - self._ttl_s
                self._cache = {key: value for key, value in self._cache.items() if value[0] >= horizon}

    def _load(self, serial: str) -> Grant:
        with self._pool.connection() as conn:
            row = conn.execute(
                "SELECT r.reporter_id, r.tenant_id, r.status, c.not_after"
                " FROM reporter_certificate c JOIN reporter r USING (reporter_id) WHERE c.serial = %s",
                (serial,),
            ).fetchone()
            if row is None:  # not cached: a certificate the CA issued but the registry never recorded
                raise Rejection(403, "certificate_unknown", f"certificate {serial} is not registered")
            reporter_id, tenant_id, status, not_after = row
            windows: dict[tuple[str, str], list[Window]] = {}
            for device_id, deployment_id, start, end in conn.execute(
                "SELECT device_id, deployment_id, valid_from, valid_to FROM assignment WHERE reporter_id = %s",
                (reporter_id,),
            ):
                windows.setdefault((device_id, deployment_id), []).append((start, end))
        return Grant(reporter_id, tenant_id, status, not_after, {key: tuple(value) for key, value in windows.items()}, self._backfill_window)
