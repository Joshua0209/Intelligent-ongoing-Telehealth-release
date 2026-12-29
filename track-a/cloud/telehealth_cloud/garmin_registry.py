"""Authorization registry in DynamoDB (docs/track-a/garmin-design.md, 2.7).

One table, `pk` + `sk` strings, three kinds of items:

* `link#<source>#<user>` / `period#<valid_from>`: one authorization period of a Garmin user for a study
  participant. Reassigning or ending is closing the old period and opening a new one; a period is never
  rewritten. `valid_to` is absent while it is open.
* `link#<source>#<user>` / `guard`: a version counter, the time of the last permission change applied, and
  two flags. `blocked`: the user deregistered or the participant withdrew, so a later "sharing is on" cannot
  resume the last period; a new enrolment clears it. `purged`: the participant's data was deleted, so the
  user has no authorization at all, not even for records measured inside a closed period. Every write that
  changes a user's periods or flags is one transaction conditioned on the version it read, so two writers
  cannot both open or close a period, and periods of one user never overlap.
* `code#<sha256>` / `code`: a single-use enrolment code (stored only as a hash), and `state#<state>` /
  `state`: the PKCE verifier of an authorization in progress and the hash of the browser nonce it is bound
  to. Both carry `ttl` for DynamoDB's expiry.

Used by the receiver, the OAuth callback (Lambda) and the loader and operator commands (ECS), so it needs
only the standard library and boto3.
"""

from __future__ import annotations

import hashlib
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any

from boto3.dynamodb.conditions import Attr, Key
from botocore.exceptions import ClientError

from telehealth_cloud.garmin_record import SOURCE

ENDED_PERMISSION = "garmin_permission"  # sharing switched off in Garmin Connect: switching it on again resumes
ENDED_DEREGISTERED = "deregistered"  # the user disconnected the project: a new authorization is needed
ENDED_WITHDRAWN = "withdrawn"  # the participant left the study
_TERMINAL = {ENDED_DEREGISTERED, ENDED_WITHDRAWN}

GUARD = "guard"
_PERIOD = "period#"
_CODE_TTL_KEEP_S = 7 * 86400  # a used or expired code stays this long after it could last be used
_STATE_TTL_S = 15 * 60
_ATTEMPTS = 6
_RETRY_REASONS = {"None", "ConditionalCheckFailed", "TransactionConflict"}
# No ambiguous characters (0/O, 1/I): a participant types the code from a sheet of paper.
_CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"


class CodeRejected(Exception):
    """The enrolment code is unknown, expired or already used."""


class AlreadyLinked(Exception):
    """The Garmin user has an open period for another participant."""


class RegistryBusy(Exception):
    """Concurrent writers kept winning: the caller may retry."""


@dataclass(frozen=True)
class Period:
    source: str
    source_user_id: str
    participant_id: str
    deployment_id: str
    valid_from: int
    valid_to: int | None = None
    ended_reason: str | None = None

    @property
    def is_open(self) -> bool:
        return self.valid_to is None


@dataclass(frozen=True)
class EnrollmentCode:
    participant_id: str
    deployment_id: str
    expires_at: int


@dataclass(frozen=True)
class FlowState:
    """An authorization in progress, as `take_state` hands it back."""

    verifier: str
    code_hash: str
    binding: str  # hash of the nonce in the cookie of the browser that started it


@dataclass(frozen=True)
class _State:
    version: int | None  # None: this user has no guard item yet
    permission_at: int
    blocked: bool
    purged: bool
    periods: tuple[Period, ...]  # ascending valid_from, so at most the last one is open


@dataclass(frozen=True)
class _Plan:
    result: Any
    writes: tuple[dict[str, Any], ...] = ()
    permission_at: int | None = None  # the guard's new values, for those the plan changes
    blocked: bool | None = None
    purged: bool | None = None

    @property
    def changes_guard(self) -> bool:
        return self.permission_at is not None or self.blocked is not None or self.purged is not None


def hash_code(code: str) -> str:
    """Hash of an enrolment code as typed: case, spaces and hyphens do not matter."""
    normal = "".join(code.upper().split()).replace("-", "")
    return hashlib.sha256(normal.encode("utf-8")).hexdigest()


def _int(value: Any) -> int:
    return int(value)


class LinkRegistry:
    def __init__(self, table: Any, *, source: str = SOURCE, clock: Callable[[], float] = time.time) -> None:
        self._table = table
        self._client = table.meta.client
        self._source = source
        self._clock = clock

    # ---- periods -------------------------------------------------------------------------------------

    def _pk(self, user_id: str) -> str:
        return f"link#{self._source}#{user_id}"

    def _period(self, item: dict[str, Any]) -> Period:
        return Period(
            source=item["source"],
            source_user_id=item["source_user_id"],
            participant_id=item["participant_id"],
            deployment_id=item["deployment_id"],
            valid_from=_int(item["valid_from"]),
            valid_to=_int(item["valid_to"]) if "valid_to" in item else None,
            ended_reason=item.get("ended_reason"),
        )

    def _load(self, user_id: str) -> _State:
        """Strongly consistent: a revocation must not be missed by a read that follows it."""
        items = self._table.query(KeyConditionExpression=Key("pk").eq(self._pk(user_id)), ConsistentRead=True)["Items"]
        version, permission_at, blocked, purged, periods = None, 0, False, False, []
        for item in items:
            if item["sk"] == GUARD:
                version, permission_at = _int(item["v"]), _int(item.get("perm_at", 0))
                blocked, purged = bool(item.get("blocked", False)), bool(item.get("purged", False))
            elif item["sk"].startswith(_PERIOD):
                periods.append(self._period(item))
        return _State(version, permission_at, blocked, purged, tuple(sorted(periods, key=lambda period: period.valid_from)))

    def periods(self, user_id: str) -> tuple[Period, ...]:
        """The user's authorization periods; none for a user whose data was purged."""
        state = self._load(user_id)
        return () if state.purged else state.periods

    def open_period(self, user_id: str) -> Period | None:
        periods = self.periods(user_id)
        return periods[-1] if periods and periods[-1].is_open else None

    def all_periods(self, *, include_purged: bool = False) -> list[Period]:
        """Every period of this source, read strongly: the loader's copy for the database. Users whose data was
        purged have none, unless `include_purged` (a withdrawal repeated after a purge must still find them)."""
        periods: list[Period] = []
        purged: set[str] = set()
        scan: dict[str, Any] = {
            "ConsistentRead": True,
            "FilterExpression": Attr("source").eq(self._source) & (Attr("sk").begins_with(_PERIOD) | Attr("sk").eq(GUARD)),
        }
        while True:
            page = self._table.scan(**scan)
            for item in page["Items"]:
                if item["sk"] == GUARD:
                    if item.get("purged"):
                        purged.add(item["source_user_id"])
                else:
                    periods.append(self._period(item))
            if "LastEvaluatedKey" not in page:
                break
            scan["ExclusiveStartKey"] = page["LastEvaluatedKey"]
        return periods if include_purged else [period for period in periods if period.source_user_id not in purged]

    def _mutate(self, user_id: str, plan: Callable[[_State], _Plan]) -> Any:
        """Read, plan, and commit as one transaction conditioned on the version read; retry if another writer won."""
        pk = self._pk(user_id)
        for _ in range(_ATTEMPTS):
            state = self._load(user_id)
            decided = plan(state)
            if not decided.writes and not decided.changes_guard:
                return decided.result
            guard: dict[str, Any] = {
                "TableName": self._table.name,
                "Item": {
                    "pk": pk,
                    "sk": GUARD,
                    "source": self._source,
                    "source_user_id": user_id,
                    "v": (state.version or 0) + 1,
                    "perm_at": state.permission_at if decided.permission_at is None else decided.permission_at,
                    "blocked": state.blocked if decided.blocked is None else decided.blocked,
                    "purged": state.purged if decided.purged is None else decided.purged,
                },
            }
            if state.version is None:
                guard["ConditionExpression"] = "attribute_not_exists(pk)"
            else:
                guard["ConditionExpression"] = "v = :v"
                guard["ExpressionAttributeValues"] = {":v": state.version}
            try:
                self._client.transact_write_items(TransactItems=[{"Put": guard}, *decided.writes])
            except ClientError as error:
                reasons = {reason.get("Code") for reason in error.response.get("CancellationReasons", [])}
                if error.response["Error"]["Code"] == "TransactionCanceledException" and reasons <= _RETRY_REASONS:
                    continue
                raise
            return decided.result
        raise RegistryBusy(f"could not update the periods of one user after {_ATTEMPTS} attempts")

    def _new_period_item(self, period: Period) -> dict[str, Any]:
        item = {
            "pk": self._pk(period.source_user_id),
            "sk": f"{_PERIOD}{period.valid_from:012d}",
            "source": period.source,
            "source_user_id": period.source_user_id,
            "participant_id": period.participant_id,
            "deployment_id": period.deployment_id,
            "valid_from": period.valid_from,
        }
        return {"Put": {"TableName": self._table.name, "Item": item, "ConditionExpression": "attribute_not_exists(sk)"}}

    def _end_item(self, period: Period, at: int, reason: str) -> dict[str, Any]:
        return {
            "Update": {
                "TableName": self._table.name,
                "Key": {"pk": self._pk(period.source_user_id), "sk": f"{_PERIOD}{period.valid_from:012d}"},
                "UpdateExpression": "SET valid_to = :at, ended_reason = :reason",
                "ConditionExpression": "attribute_not_exists(valid_to)",
                "ExpressionAttributeValues": {":at": at, ":reason": reason},
            }
        }

    @staticmethod
    def _open(state: _State) -> Period | None:
        return state.periods[-1] if state.periods and state.periods[-1].is_open else None

    @staticmethod
    def _last_end(state: _State) -> int:
        return max((period.valid_to or 0 for period in state.periods), default=0)

    def end_period(self, user_id: str, at: int, reason: str) -> Period | None:
        """Close the open period at `at` (not before it began); None if there was none. Idempotent.

        Deregistering and withdrawing also mark the user `blocked`, even when sharing was already off and no
        period is open: a "sharing is on" notification that arrives later must not resume the study. A user
        the registry has never seen is left alone, so the endpoint cannot be made to create items."""

        def plan(state: _State) -> _Plan:
            if not state.periods:
                return _Plan(None)
            blocked = True if reason in _TERMINAL and not state.blocked else None
            open_period = self._open(state)
            if open_period is None:
                return _Plan(None, blocked=blocked)
            end = max(at, open_period.valid_from)
            ended = replace(open_period, valid_to=end, ended_reason=reason)
            return _Plan(ended, (self._end_item(open_period, end, reason),), state.permission_at, blocked)

        return self._mutate(user_id, plan)

    def purge(self, user_id: str) -> bool:
        """Remove every authorization of this user: nothing is accepted or loaded for them any more, not even
        a record measured inside a period that has ended. For a withdrawal that deletes the data, so that a
        late push cannot bring it back. False for a user the registry has never seen."""

        def plan(state: _State) -> _Plan:
            if not state.periods or state.purged:
                return _Plan(False)
            return _Plan(True, purged=True, blocked=True)

        return self._mutate(user_id, plan)

    def apply_permission(self, user_id: str, granted: bool, at: int) -> str:
        """Apply a `userPermissionsChange`: 'ended', 'resumed' or 'ignored'.

        Notifications can arrive out of order, so the last change wins by its own time: one at or before the
        last applied is ignored. Switching sharing off ends the open period at the change time; switching it
        on again resumes only a period that sharing itself ended, never one that a deregistration or a
        withdrawal ended, and never for a blocked or purged user. A user the registry has never seen is
        ignored, so the endpoint cannot be made to create items."""

        def plan(state: _State) -> _Plan:
            if not state.periods or at <= state.permission_at:
                return _Plan("ignored")
            open_period = self._open(state)
            if not granted:
                if open_period is None or at <= open_period.valid_from:
                    return _Plan("ignored", permission_at=at)
                return _Plan("ended", (self._end_item(open_period, at, ENDED_PERMISSION),), at)
            last = state.periods[-1]
            resumable = (
                open_period is None
                and not state.blocked
                and not state.purged
                and last.ended_reason == ENDED_PERMISSION
                and at >= self._last_end(state)
            )
            if resumable:
                resumed = Period(last.source, last.source_user_id, last.participant_id, last.deployment_id, at)
                return _Plan("resumed", (self._new_period_item(resumed),), at)
            return _Plan("ignored", permission_at=at)

        return self._mutate(user_id, plan)

    # ---- enrolment ------------------------------------------------------------------------------------

    def issue_code(self, participant_id: str, deployment_id: str, ttl_s: float) -> str:
        """A single-use code for one participant, valid for `ttl_s`. Returned once; only its hash is stored."""
        code = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(12))
        now = int(self._clock())
        expires_at = now + int(ttl_s)
        self._table.put_item(
            Item={
                "pk": f"code#{hash_code(code)}",
                "sk": "code",
                "participant_id": participant_id,
                "deployment_id": deployment_id,
                "issued_at": now,
                "expires_at": expires_at,
                "ttl": expires_at + _CODE_TTL_KEEP_S,
            },
            ConditionExpression="attribute_not_exists(pk)",
        )
        return "-".join(code[index : index + 4] for index in range(0, 12, 4))

    def revoke_codes(self, participant_id: str) -> int:
        """Delete the participant's codes that nobody has used yet: a withdrawal must not leave a way back in."""
        revoked = 0
        scan: dict[str, Any] = {
            "ConsistentRead": True,
            "FilterExpression": Attr("pk").begins_with("code#") & Attr("participant_id").eq(participant_id) & Attr("consumed_by").not_exists(),
        }
        while True:
            page = self._table.scan(**scan)
            for item in page["Items"]:
                try:
                    # Not a code that was used after the scan: it stays as the record of that authorization,
                    # whose period the caller's next read of the registry sees.
                    self._table.delete_item(
                        Key={"pk": item["pk"], "sk": item["sk"]}, ConditionExpression="attribute_not_exists(consumed_by)"
                    )
                except ClientError as error:
                    if error.response["Error"]["Code"] != "ConditionalCheckFailedException":
                        raise
                    continue
                revoked += 1
            if "LastEvaluatedKey" not in page:
                return revoked
            scan["ExclusiveStartKey"] = page["LastEvaluatedKey"]

    def _code_item(self, code_hash: str) -> dict[str, Any] | None:
        item = self._table.get_item(Key={"pk": f"code#{code_hash}", "sk": "code"}, ConsistentRead=True).get("Item")
        if item is None or "consumed_by" in item or _int(item["expires_at"]) <= self._clock():
            return None
        return item

    def check_code(self, code_hash: str) -> EnrollmentCode | None:
        """The code if it can still be used. Does not consume it."""
        item = self._code_item(code_hash)
        if item is None:
            return None
        return EnrollmentCode(item["participant_id"], item["deployment_id"], _int(item["expires_at"]))

    def enroll(self, user_id: str, code_hash: str) -> tuple[Period, bool]:
        """Consume the code and open a period for `user_id`, in one transaction: (period, created).

        A user who already has an open period for the same participant, and presents a usable code of that
        participant, is already enrolled: that period is returned, created=False, and the code is not consumed.
        `CodeRejected`: the code cannot be used. `AlreadyLinked`: the user has an open period that this code
        does not match; nothing is changed, so the caller must not undo the existing link. A new period clears
        the user's `blocked` flag: the participant authorized again with a fresh code."""

        def plan(state: _State) -> _Plan:
            item = self._code_item(code_hash)
            open_period = self._open(state)
            if open_period is not None:
                if item is not None and open_period.participant_id == item["participant_id"]:
                    return _Plan((open_period, False))
                raise AlreadyLinked
            if item is None:
                raise CodeRejected
            now = int(self._clock())
            period = Period(
                self._source, user_id, item["participant_id"], item["deployment_id"], max(now, self._last_end(state))
            )
            use_code = {
                "Update": {
                    "TableName": self._table.name,
                    "Key": {"pk": f"code#{code_hash}", "sk": "code"},
                    "UpdateExpression": "SET consumed_by = :user, consumed_at = :now",
                    "ConditionExpression": "attribute_exists(pk) AND attribute_not_exists(consumed_by) AND expires_at > :now",
                    "ExpressionAttributeValues": {":user": user_id, ":now": now},
                }
            }
            return _Plan((period, True), (self._new_period_item(period), use_code), state.permission_at, blocked=False)

        return self._mutate(user_id, plan)

    # ---- authorization in progress -----------------------------------------------------------------------

    def save_state(self, state: str, verifier: str, code_hash: str, binding: str) -> None:
        expires_at = int(self._clock()) + _STATE_TTL_S
        self._table.put_item(
            Item={
                "pk": f"state#{state}",
                "sk": "state",
                "verifier": verifier,
                "code_hash": code_hash,
                "binding": binding,
                "expires_at": expires_at,
                "ttl": expires_at + 3600,
            }
        )

    def take_state(self, state: str) -> FlowState | None:
        """An authorization in progress, consumed: a `state` works once."""
        old = self._table.delete_item(Key={"pk": f"state#{state}", "sk": "state"}, ReturnValues="ALL_OLD").get("Attributes")
        if old is None or _int(old["expires_at"]) <= self._clock():
            return None
        return FlowState(old["verifier"], old["code_hash"], old["binding"])
