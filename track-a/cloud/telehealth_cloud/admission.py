"""Who gets to spend the Query API's scarce resources: control-store connections and worker threads.

Three limits, in the order a request meets them, each answering with 429 and a `Retry-After`:

1. A failed-authentication budget per client source. A source that keeps sending missing, malformed or unknown
   tokens is refused before anything is looked up, so guessing tokens is slow and cannot starve anyone else.
2. A small pool for token lookups, separate from the work pool: a flood of well-formed wrong tokens from many
   sources can use up at most this many control-store connections at once.
3. After authentication, a cap on concurrent requests per tenant and one for the whole process, so a single tenant
   cannot occupy every worker.

Everything here is in memory and bounded; nothing caches whether a token is valid (revocation takes effect on the
next request), only how many failures a source has had.
"""

from __future__ import annotations

import ipaddress
import logging
import math
import re
import threading
from collections import OrderedDict
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Final

from telehealth_cloud.batch import Rejection
from telehealth_cloud.config import Settings
from telehealth_cloud.registry import TOKEN_BYTES

log = logging.getLogger("telehealth_cloud.query")

# `secrets.token_urlsafe(TOKEN_BYTES)`: unpadded base64url, 4 characters per 3 bytes. Anything else cannot be a
# token we issued, so it is refused without a lookup.
TOKEN_LENGTH: Final = math.ceil(TOKEN_BYTES * 4 / 3)
_TOKEN_SHAPE = re.compile(rf"[A-Za-z0-9_-]{{{TOKEN_LENGTH}}}", re.ASCII)
# An IPv6 customer gets a whole /64, so rotating through addresses of one prefix does not buy a fresh budget.
_IPV6_PREFIX = 64
UNKNOWN_SOURCE: Final = "unknown"


class Throttled(Exception):
    """Refused for now (429); the same request is fine later."""

    def __init__(self, reason: str, retry_after_s: int | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.retry_after_s = retry_after_s  # None: the service-wide default


def bearer_token(authorization: str | None) -> str:
    """The token in `Authorization: Bearer <token>`, or a 401 without any lookup when it cannot be one of ours."""
    scheme, _, token = (authorization or "").partition(" ")
    token = token.strip()
    if scheme.lower() != "bearer" or not token:
        raise Rejection(401, "token_required", "send the header Authorization: Bearer <token>")
    if _TOKEN_SHAPE.fullmatch(token) is None:
        raise Rejection(401, "token_invalid", "the token is unknown, expired or revoked")
    return token


def client_source(forwarded_for: Sequence[str], peer: str | None, trusted_hops: int) -> str:
    """The address a request is counted under.

    The `trusted_hops` proxies in front of this service each append the peer they saw to `X-Forwarded-For`, so the
    entry that many from the right is the first one nobody we do not control could have written; everything left of
    it is the client's own claim. Without a proxy (0 hops), or when the header is missing, short or not an address,
    the socket peer is used.
    """
    if trusted_hops > 0:
        entries = [entry.strip() for header in forwarded_for for entry in header.split(",")]
        if len(entries) >= trusted_hops:
            source = _normalized(entries[-trusted_hops])
            if source is not None:
                return source
    return _normalized(peer) or UNKNOWN_SOURCE


def _normalized(text: str | None) -> str | None:
    try:
        address = ipaddress.ip_address(text or "")
    except ValueError:
        return None
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is not None:
            return str(address.ipv4_mapped)
        return str(ipaddress.ip_network((address, _IPV6_PREFIX), strict=False))
    return str(address)


@dataclass(slots=True)
class _Window:
    ends_at: float
    failures: int = 0


class FailureBudget:
    """Failed authentications per source in a fixed window, with a hard cap on how many sources are remembered.

    Windows are created in order and last equally long, so the map is ordered by expiry: stale entries are dropped
    from the front, and when a flood of distinct sources fills it, the oldest window is forgotten first. That
    can give such a source a fresh budget, but never lets the map grow, and the lookup pool bounds what any
    number of sources can cost together.
    """

    def __init__(self, max_failures: int, window_s: float, max_sources: int, monotonic: Callable[[], float]) -> None:
        self._max_failures = max_failures
        self._window_s = window_s
        self._max_sources = max_sources
        self._monotonic = monotonic
        self._windows: OrderedDict[str, _Window] = OrderedDict()
        self._lock = threading.Lock()

    def __len__(self) -> int:
        return len(self._windows)

    def retry_after(self, source: str) -> int | None:
        """Seconds until the source may try again, or None while it still has budget."""
        now = self._monotonic()
        with self._lock:
            window = self._windows.get(source)
            if window is None or window.ends_at <= now or window.failures < self._max_failures:
                return None
            return max(1, math.ceil(window.ends_at - now))

    def record(self, source: str) -> bool:
        """Counts one failure; True when it used up the source's budget."""
        now = self._monotonic()
        with self._lock:
            while self._windows and next(iter(self._windows.values())).ends_at <= now:
                self._windows.popitem(last=False)
            window = self._windows.get(source)
            if window is None:
                if len(self._windows) >= self._max_sources:
                    self._windows.popitem(last=False)
                window = self._windows[source] = _Window(now + self._window_s)
            window.failures += 1
            return window.failures == self._max_failures


class Admission:
    def __init__(self, settings: Settings, monotonic: Callable[[], float]) -> None:
        self._failures = FailureBudget(
            settings.query_auth_failures, settings.query_auth_window_s, settings.query_auth_max_sources, monotonic
        )
        self._verifying = threading.BoundedSemaphore(settings.query_verify_inflight)
        self._max_working = settings.max_inflight
        self._max_per_tenant = settings.query_tenant_inflight
        self._working: dict[str, int] = {}  # tenants with a request in flight; an entry is gone when it reaches 0
        self._working_total = 0
        self._lock = threading.Lock()

    @property
    def failures(self) -> FailureBudget:
        return self._failures

    def check_source(self, source: str) -> None:
        retry_after = self._failures.retry_after(source)
        if retry_after is not None:
            raise Throttled("too_many_auth_failures", retry_after)

    def record_failure(self, source: str) -> None:
        if self._failures.record(source):
            log.warning("source %s used up its failed-authentication budget", source)

    @contextmanager
    def verifying(self) -> Iterator[None]:
        """A token lookup in progress. Never waits: a busy pool answers 429 instead of queueing behind a flood."""
        if not self._verifying.acquire(blocking=False):
            raise Throttled("verification_busy")
        try:
            yield
        finally:
            self._verifying.release()

    @contextmanager
    def working(self, tenant_id: str) -> Iterator[None]:
        """An authenticated request in progress, within its tenant's share and the process's total."""
        with self._lock:
            if self._working.get(tenant_id, 0) >= self._max_per_tenant:
                raise Throttled("tenant_overloaded")
            if self._working_total >= self._max_working:
                raise Throttled("overloaded")
            self._working[tenant_id] = self._working.get(tenant_id, 0) + 1
            self._working_total += 1
        try:
            yield
        finally:
            with self._lock:
                self._working_total -= 1
                if self._working[tenant_id] == 1:
                    del self._working[tenant_id]
                else:
                    self._working[tenant_id] -= 1
