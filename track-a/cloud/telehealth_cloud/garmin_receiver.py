"""Lambda handler for Garmin Health API push (deploy/garmin; docs/track-a/garmin-design.md, 2.2 and 2.7).

`POST /garmin/push/{token}`. Garmin waits 30 seconds and resends for 7 days after any answer but 200, so
the answer says what happened to the data:

* the caller is not Garmin (source address outside the published ranges, or a wrong path token): 403;
* the body is too large, not JSON, or a record lacks the user ID or time that attribution needs: 413 or 400,
  and an alarm, because Garmin will resend an unfixable body for a week and then it is lost;
* the authorization registry cannot be read: 503 (permissions are never relaxed to keep traffic flowing);
* otherwise every record of a collected summary type whose measurement interval overlaps an authorization
  period of its user is written to S3 (`raw/garmin/user=<id>/<type>/...`), and the answer is 200 once all
  of those writes succeeded; a record outside every period is dropped and counted, never stored. A push
  with nothing left to store is also 200: refusing it would only make Garmin resend it.

Deregistrations and permission changes update the registry. The notifications and the data arrive
separately and in no fixed order, so the loader checks measurement time against the periods again.

Logs carry counts, summary types and record digests, never a body. Standard library and boto3 only.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import boto3
from botocore.exceptions import BotoCoreError, ClientError

from telehealth_cloud.garmin_oauth import TokenVault
from telehealth_cloud.garmin_record import (
    COLLECTED_TYPES,
    DEREGISTRATIONS,
    HEALTH_EXPORT,
    NOTIFICATION_TYPES,
    PERMISSIONS_CHANGE,
    RecordError,
    Window,
    digest,
    raw_key,
    summary_lists,
    user_id,
    window,
)
from telehealth_cloud.garmin_registry import ENDED_DEREGISTERED, LinkRegistry, Period, RegistryBusy

log = logging.getLogger(__name__)
log.setLevel(logging.INFO)  # Lambda's root logger starts at WARNING; the botocore loggers stay there

# The most a synchronous Lambda invocation can carry: no smaller limit, so Garmin's largest push is not refused.
MAX_BODY_BYTES = 6 * 1024 * 1024
PUSH_TOKEN_TTL_S = 300.0
# CloudWatch's metric filter on this word raises the alarm (deploy/garmin).
ALARM = "ALARM"

_AWS_ERRORS = (ClientError, BotoCoreError, RegistryBusy)
_OK = {"statusCode": 200, "headers": {"content-type": "application/json"}, "body": "{}"}


def _reply(status: int, reason: str) -> dict[str, Any]:
    return {"statusCode": status, "headers": {"content-type": "application/json"}, "body": json.dumps({"error": reason})}


@dataclass(frozen=True)
class _Notification:
    kind: str
    user: str
    permissions: tuple[str, ...] = ()
    changed_at: int = 0


@dataclass(frozen=True)
class _Record:
    summary_type: str
    user: str
    window: Window
    body: dict[str, Any]


@dataclass(frozen=True)
class _Push:
    notifications: tuple[_Notification, ...]
    records: tuple[_Record, ...]
    unsupported: int  # records of summary types the project does not collect


def _notification(kind: str, record: dict[str, Any]) -> _Notification:
    user = user_id(record)
    if kind == DEREGISTRATIONS:
        return _Notification(kind, user)
    permissions, changed_at = record.get("permissions"), record.get("changeTimeInSeconds")
    if not isinstance(permissions, list) or not all(isinstance(entry, str) for entry in permissions):
        raise RecordError("permissions is not a list of strings")
    if isinstance(changed_at, bool) or not isinstance(changed_at, int | float) or changed_at < 0:
        raise RecordError("changeTimeInSeconds is not a time")
    return _Notification(kind, user, tuple(permissions), int(changed_at))


def parse_push(body: Any) -> _Push:
    """Validate everything before anything is done: a body that is refused leaves no partial effect."""
    notifications: list[_Notification] = []
    records: list[_Record] = []
    unsupported = 0
    for kind, entries in summary_lists(body).items():
        if kind in NOTIFICATION_TYPES:
            notifications.extend(_notification(kind, entry) for entry in entries)
        elif kind in COLLECTED_TYPES:
            records.extend(_Record(kind, user_id(entry), window(kind, entry), entry) for entry in entries)
        else:
            unsupported += len(entries)
    return _Push(tuple(notifications), tuple(records), unsupported)


class Receiver:
    def __init__(
        self,
        *,
        registry: LinkRegistry,
        vault: TokenVault,
        s3: Any,
        bucket: str,
        networks: list[str],
        push_token: Callable[[], str | None],
        cache_ttl_s: float = 60.0,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
        new_id: Callable[[], str] = lambda: uuid.uuid4().hex,
    ) -> None:
        self._registry = registry
        self._vault = vault
        self._s3 = s3
        self._bucket = bucket
        self._networks = [ipaddress.ip_network(cidr) for cidr in networks]
        self._push_token = push_token
        self._cache_ttl_s = cache_ttl_s
        self._clock = clock
        self._monotonic = monotonic
        self._new_id = new_id
        self._cache: dict[str, tuple[float, tuple[Period, ...]]] = {}

    def _from_garmin(self, address: str) -> bool:
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            return False
        return any(ip in network for network in self._networks)

    def _periods(self, user: str, read: set[str], *, force: bool = False) -> tuple[Period, ...]:
        """The user's periods, reused for `cache_ttl_s` counted from when the read began. A read that fails
        is not answered from an expired entry: the caller says 503. `read` collects the users this push has
        read from the registry. A user without periods is not cached: one enrolled a moment ago must count."""
        entry = self._cache.get(user)
        if not force and entry is not None and self._monotonic() - entry[0] < self._cache_ttl_s:
            return entry[1]
        began = self._monotonic()
        periods = self._registry.periods(user)
        read.add(user)
        if periods:
            self._cache[user] = (began, periods)
        else:
            self._cache.pop(user, None)
        return periods

    def _authorized(self, record: _Record, read: set[str]) -> bool:
        def covers(periods: tuple[Period, ...]) -> bool:
            return any(record.window.overlaps(period.valid_from, period.valid_to) for period in periods)

        if covers(self._periods(record.user, read)):
            return True
        # Another warm instance may have opened or resumed a period since this one cached its answer, and an
        # acknowledged record is never resent: read once more, from the registry, before dropping it.
        return record.user not in read and covers(self._periods(record.user, read, force=True))

    def _apply(self, notification: _Notification) -> None:
        user = notification.user
        if notification.kind == DEREGISTRATIONS:
            self._registry.end_period(user, int(self._clock()), ENDED_DEREGISTERED)
            self._vault.delete(user)
        elif notification.kind == PERMISSIONS_CHANGE:
            self._registry.apply_permission(user, HEALTH_EXPORT in notification.permissions, notification.changed_at)
        self._cache.pop(user, None)

    def _store(self, kept: dict[tuple[str, str], list[dict[str, Any]]], raw_sha: str, dropped: int) -> None:
        received = datetime.fromtimestamp(self._clock(), UTC)
        stamp = received.strftime("%Y%m%dT%H%M%S%fZ")
        for (user, summary_type), entries in kept.items():
            self._s3.put_object(
                Bucket=self._bucket,
                Key=raw_key(user, summary_type, stamp, self._new_id()),
                Body=json.dumps({summary_type: entries}, separators=(",", ":"), ensure_ascii=False).encode("utf-8"),
                ContentType="application/json",
                Metadata={
                    "received-at": received.isoformat(),
                    "body-sha256": raw_sha,
                    "kept": str(len(entries)),
                    "dropped": str(dropped),
                },
            )

    def handle(self, event: dict[str, Any]) -> dict[str, Any]:
        address = (event.get("requestContext") or {}).get("http", {}).get("sourceIp", "")
        if not self._from_garmin(address):
            log.warning("push refused: source address outside Garmin's ranges")
            return _reply(403, "forbidden")
        try:
            expected = self._push_token()
        except _AWS_ERRORS:
            log.exception("%s push not read: the path token cannot be read", ALARM)
            return _reply(503, "unavailable")
        if not expected:
            log.error("%s push not read: no path token is configured", ALARM)
            return _reply(503, "unavailable")
        given = (event.get("pathParameters") or {}).get("token", "")
        if not hmac.compare_digest(given.encode("utf-8"), expected.encode("utf-8")):
            log.warning("push refused: wrong path token")
            return _reply(403, "forbidden")

        raw = event.get("body") or ""
        try:
            data = base64.b64decode(raw) if event.get("isBase64Encoded") else raw.encode("utf-8")
        except ValueError:
            data = b""
        if len(data) > MAX_BODY_BYTES:
            log.error("%s push refused: %d bytes exceed the limit; Garmin will resend it", ALARM, len(data))
            return _reply(413, "too_large")
        try:
            push = parse_push(json.loads(data))
        except (ValueError, RecordError, RecursionError) as error:
            # The reason is safe to log: RecordError messages name a field or a validated summary type, never a
            # payload value, and JSON errors carry only a position.
            log.error(
                "%s push refused: not attributable (%s: %s); Garmin will resend it", ALARM, type(error).__name__, error
            )
            return _reply(400, "bad_request")

        kept: dict[tuple[str, str], list[dict[str, Any]]] = {}
        read: set[str] = set()
        try:
            for notification in push.notifications:
                self._apply(notification)
            for record in push.records:
                if self._authorized(record, read):
                    kept.setdefault((record.user, record.summary_type), []).append(record.body)
        except _AWS_ERRORS:
            log.exception("%s push not stored: the registry is unavailable", ALARM)
            return _reply(503, "unavailable")
        dropped = len(push.records) - sum(len(entries) for entries in kept.values())
        try:
            self._store(kept, hashlib.sha256(data).hexdigest(), dropped)
        except _AWS_ERRORS:
            digests = [digest(entry) for entries in kept.values() for entry in entries]
            log.exception("%s push not stored: S3 write failed; record digests %s", ALARM, digests)
            return _reply(503, "unavailable")
        log.info(
            "push: %d notifications, kept %d, dropped %d unauthorized, %d of unsupported types, types %s",
            len(push.notifications),
            len(push.records) - dropped,
            dropped,
            push.unsupported,
            sorted({record.summary_type for record in push.records}),
        )
        return _OK


_receiver: Receiver | None = None


def _build_receiver(env: dict[str, str] | os._Environ[str]) -> Receiver:
    secrets_client = boto3.client("secretsmanager")
    cached: list[tuple[float, str | None]] = []

    def push_token() -> str | None:
        if cached and time.monotonic() - cached[0][0] < PUSH_TOKEN_TTL_S:
            return cached[0][1]
        try:
            value = secrets_client.get_secret_value(SecretId=env["PUSH_TOKEN_SECRET_ID"])["SecretString"].strip()
        except ClientError as error:
            if error.response["Error"]["Code"] != "ResourceNotFoundException":
                raise
            value = None  # the secret exists but has no value yet
        cached[:] = [(time.monotonic(), value)]
        return value

    return Receiver(
        registry=LinkRegistry(boto3.resource("dynamodb").Table(env["TABLE_NAME"])),
        vault=TokenVault(secrets_client, env["TOKEN_SECRET_PREFIX"]),
        s3=boto3.client("s3"),
        bucket=env["BUCKET"],
        networks=[cidr for cidr in env["GARMIN_CIDRS"].split(",") if cidr],
        push_token=push_token,
        cache_ttl_s=float(env.get("AUTH_CACHE_TTL_S", "60")),
    )


def lambda_handler(event: dict[str, Any], context: object) -> dict[str, Any]:
    """API Gateway HTTP API (payload 2.0) proxy handler for POST /garmin/push/{token}."""
    global _receiver
    if _receiver is None:
        try:
            _receiver = _build_receiver(os.environ)
        except (KeyError, ValueError) + _AWS_ERRORS:
            log.exception("%s the receiver is not configured", ALARM)
            return _reply(503, "unavailable")
    return _receiver.handle(event)
