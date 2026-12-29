"""Loader of Garmin push records from S3 into the wearable tables, and the operator's two chores that
belong with it: renewing stored tokens and withdrawing a participant (docs/track-a/garmin-design.md, 2.2
to 2.7).

`load` is safe to run any time and as often as wanted: it replaces `wearable_link` with the registry's
periods, then reads the raw objects it has not finished yet and applies each record through
`wearable_store.adopt`. Reading the same object again changes nothing (rule 1), so a run that stops halfway
or a second loader running by mistake loses and duplicates nothing; an advisory lock keeps two runs apart
anyway. A record whose measurement time lies outside every period of its user is not loaded: the receiver
checked this at reception, but a period may have ended since (a deregistration travels separately from the
data).
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import psycopg
from botocore.exceptions import BotoCoreError, ClientError

from telehealth_cloud import wearable_store
from telehealth_cloud.garmin_oauth import GarminApi, GarminError, TokenVault
from telehealth_cloud.garmin_record import (
    COLLECTED_TYPES,
    RAW_PREFIX,
    SOURCE,
    RecordError,
    digest,
    summary_lists,
    user_id,
    user_prefix,
    window,
)
from telehealth_cloud.garmin_registry import ENDED_WITHDRAWN, LinkRegistry, Period
from telehealth_cloud.wearable_decode import DecodeError, decode

log = logging.getLogger(__name__)

ALARM = "ALARM"
# Arbitrary constant: one loader run, or one withdrawal's deletion, at a time.
_LOADER_LOCK = 7_414_202
_KEY = re.compile(
    rf"{re.escape(RAW_PREFIX)}user=(?P<user>[A-Za-z0-9-]{{1,64}})/(?P<type>[A-Za-z][A-Za-z0-9]{{0,39}})/"
    r"(?P<stamp>\d{8}T\d{12}Z)-[0-9a-f]+\.json"
)
_STAMP = "%Y%m%dT%H%M%S%fZ"
REFRESH_WITHIN_S = 30 * 86400
_ALREADY_GONE = {401, 403, 404}  # Garmin no longer knows the token: the registration is already removed
# How long a withdrawal waits after purging for the receiver to stop writing. A warm receiver may serve an
# answer cached for up to `auth_cache_ttl_s` (counted from when it read, at most 90, deploy/garmin/variables.tf)
# and a request that started on it runs up to the Lambda timeout (25 s) before its object is written.
SETTLE_S = 120.0
_AWS_ERRORS = (ClientError, BotoCoreError)


class LoaderBusy(Exception):
    """Another loader run, or a withdrawal, holds the lock."""


@dataclass
class LoadReport:
    objects: int = 0  # not yet loaded when the run began
    loaded: int = 0
    unauthorized: int = 0  # records outside every period of their user
    rejected: int = 0  # records the decoder, the key or the database refused; their objects are tried again next run
    failed_objects: int = 0  # objects that could not be read
    outcomes: Counter[str] = field(default_factory=Counter)

    @property
    def ok(self) -> bool:
        return not (self.rejected or self.failed_objects)


@contextmanager
def exclusive(conn: psycopg.Connection, *, wait: bool) -> Iterator[None]:
    """The loader's lock: whoever writes rows that withdrawing a participant has to delete takes it, so the deletion
    never runs between such a writer's check and its write. `conn` must be in autocommit mode."""
    if wait:
        conn.execute("SELECT pg_advisory_lock(%s)", (_LOADER_LOCK,))
    elif not conn.execute("SELECT pg_try_advisory_lock(%s)", (_LOADER_LOCK,)).fetchone()[0]:
        raise LoaderBusy
    try:
        yield
    finally:
        conn.execute("SELECT pg_advisory_unlock(%s)", (_LOADER_LOCK,))


def _list_keys(s3: Any, bucket: str, prefix: str = RAW_PREFIX) -> list[str]:
    keys: list[str] = []
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
        keys.extend(entry["Key"] for entry in page.get("Contents", []))
    return keys


def _already_loaded(conn: psycopg.Connection, keys: list[str]) -> set[str]:
    rows = conn.execute("SELECT object_key FROM wearable_loaded_object WHERE object_key = ANY(%s)", (keys,))
    return {row[0] for row in rows}


def _load_object(
    conn: psycopg.Connection, s3: Any, bucket: str, key: str, match: re.Match[str], periods: dict[str, list[Period]], report: LoadReport
) -> None:
    received_at = datetime.strptime(match["stamp"], _STAMP).replace(tzinfo=UTC)
    lists = summary_lists(json.loads(s3.get_object(Bucket=bucket, Key=key)["Body"].read()))
    rejected = 0
    with conn.transaction():
        for summary_type, records in lists.items():
            if summary_type != match["type"] or summary_type not in COLLECTED_TYPES:
                rejected += len(records)
                continue
            for record in records:
                try:
                    user = user_id(record)
                    interval = window(summary_type, record)
                    if user != match["user"]:
                        raise RecordError("record of another user in this object")
                    if not any(interval.overlaps(period.valid_from, period.valid_to) for period in periods.get(user, ())):
                        report.unauthorized += 1
                        continue
                    decoded = decode(summary_type, record)
                except (RecordError, DecodeError) as error:
                    log.error("%s a record in %s was refused: %s", ALARM, key, error)
                    rejected += 1
                    continue
                try:
                    # A savepoint: a record the database refuses undoes only itself, not the object's other records.
                    with conn.transaction():
                        outcome = wearable_store.adopt(
                            conn, wearable_store.Received(user, decoded, record, digest(record), received_at)
                        )
                except (psycopg.errors.DataError, psycopg.errors.IntegrityError) as error:
                    log.error("%s a record in %s was refused by the database: %s", ALARM, key, type(error).__name__)
                    rejected += 1
                    continue
                report.outcomes[outcome] += 1
                if outcome.startswith("conflict"):
                    log.warning("%s two versions of one %s record differ; see wearable_conflict (%s)", ALARM, summary_type, outcome)
        if not rejected:
            conn.execute("INSERT INTO wearable_loaded_object (object_key) VALUES (%s) ON CONFLICT DO NOTHING", (key,))
    report.rejected += rejected
    report.loaded += 0 if rejected else 1


def load(conn: psycopg.Connection, s3: Any, bucket: str, registry: LinkRegistry, *, reload: bool = False) -> LoadReport:
    """One loader run. `conn` must be in autocommit mode. `reload` reads every object again, which is what
    to do after a period was corrected."""
    report = LoadReport()
    with exclusive(conn, wait=False):
        # List first, read the registry second. The receiver stores a record only while its period exists,
        # so a period that authorized an object listed here was written before the listing and the strongly
        # consistent read that follows sees it. Read in the other order, an object stored right after a
        # period opened could be judged unauthorized and marked done for good.
        keys = _list_keys(s3, bucket)
        all_periods = registry.all_periods()
        with conn.transaction():
            wearable_store.sync_links(conn, all_periods)
        periods: dict[str, list[Period]] = defaultdict(list)
        for period in all_periods:
            periods[period.source_user_id].append(period)
        if keys and not reload:
            done = _already_loaded(conn, keys)
            keys = [key for key in keys if key not in done]
        # S3 lists by key: per user and summary type that is reception order. Between keys the order does not
        # matter, since `adopt` reaches the same result whichever version it sees first.
        pending = [(key, match) for key in keys if (match := _KEY.fullmatch(key))]
        report.objects = len(pending)
        for key, match in pending:
            try:
                _load_object(conn, s3, bucket, key, match, periods, report)
            except (*_AWS_ERRORS, ValueError) as error:
                log.error("%s %s could not be read: %s", ALARM, key, type(error).__name__)
                report.failed_objects += 1
    return report


def refresh_tokens(vault: TokenVault, api: GarminApi, now: float | None = None) -> tuple[int, int]:
    """Renew the tokens whose refresh token expires within 30 days (Garmin's lasts 3 months and is replaced
    with every refresh). Returns (refreshed, failed)."""
    now = time.time() if now is None else now
    refreshed = failed = 0
    for user in vault.user_ids():
        tokens = vault.load(user)
        if tokens is None or tokens.refresh_expires_at - now > REFRESH_WITHIN_S:
            continue
        try:
            vault.save(user, api.refresh(tokens.refresh_token))
            refreshed += 1
        except (GarminError, *_AWS_ERRORS) as error:
            log.error("%s a token could not be renewed: %s", ALARM, type(error).__name__)
            failed += 1
    return refreshed, failed


class WithdrawFailed(Exception):
    """Objects of a withdrawn participant could not be deleted from S3; the withdrawal can be run again."""


@dataclass
class WithdrawReport:
    users: list[str]
    shared: list[str] = field(default_factory=list)  # accounts that also had periods of another participant
    unregistered: int = 0
    failed: int = 0
    objects_deleted: int = 0
    rows_deleted: int = 0
    codes_revoked: int = 0


def _delete_prefix(s3: Any, bucket: str, prefix: str) -> int:
    """Delete every object under a prefix. S3 answers 200 even when single keys fail, so the answer is read."""
    keys = _list_keys(s3, bucket, prefix)
    for start in range(0, len(keys), 1000):
        batch = keys[start : start + 1000]
        answer = s3.delete_objects(Bucket=bucket, Delete={"Objects": [{"Key": key} for key in batch], "Quiet": True})
        if answer.get("Errors"):
            raise WithdrawFailed(f"{len(answer['Errors'])} of {len(batch)} objects were not deleted ({answer['Errors'][0].get('Code')})")
    return len(keys)


def _unregister(user: str, vault: TokenVault, api: GarminApi, now: float) -> bool:
    """Tell Garmin the user disconnected (OAuth2 PKCE spec section 6), then drop the stored token.

    A refresh replaces Garmin's refresh token, so the new pair is stored before the registration is deleted:
    if that call fails, a retry starts from tokens Garmin still knows. Only the delete's own 401, 403 or 404
    mean the registration is already gone; a refused refresh says nothing about it."""
    tokens = vault.load(user)
    if tokens is None:
        log.warning("a Garmin user has no stored token: the registration cannot be removed from here")
        return True
    try:
        if not tokens.access_valid(now):
            tokens = api.refresh(tokens.refresh_token)
            vault.save(user, tokens)
    except (GarminError, *_AWS_ERRORS) as error:
        log.error("%s a token could not be renewed to remove a registration: %s", ALARM, type(error).__name__)
        return False
    try:
        api.delete_registration(tokens.access_token)
    except GarminError as error:
        if error.status not in _ALREADY_GONE:
            log.error("%s the registration of a user could not be removed (status %s)", ALARM, error.status)
            return False
    vault.delete(user)
    return True


def withdraw(
    participant_id: str,
    *,
    registry: LinkRegistry,
    vault: TokenVault,
    api: GarminApi,
    s3: Any,
    bucket: str,
    conn: psycopg.Connection | None,
    delete_data: bool,
    now: float | None = None,
    settle_s: float = SETTLE_S,
    sleep: Callable[[float], None] = time.sleep,
) -> WithdrawReport:
    """A participant leaves the study: revoke their unused enrolment codes, end their periods, remove the Garmin
    registrations and tokens and, with `delete_data`, delete their raw objects and database rows. Without it
    the data stays as the consent document says. Ending the periods is the step that matters: nothing is
    stored or loaded for them afterwards.

    The codes go first: from then on no new authorization of this participant can start, and one that finished
    before is a period the registry read that follows sees. Revoking last would leave the time of the Garmin
    calls for a participant to authorize again after the periods were read, and keep the data flowing.

    A Garmin account that has had periods of another participant too is not touched beyond ending this
    participant's own open period and unregistering it: its objects and rows are shared and are listed in
    `report.shared` for the operator to sort out. Deleting data first purges the accounts in the registry (a
    late push could otherwise bring the data back: it overlaps the closed period), waits `settle_s` for
    warm receivers to drop their cached authorization, and only then deletes."""
    moment = int(time.time() if now is None else now)
    codes_revoked = registry.revoke_codes(participant_id)
    everything = registry.all_periods(include_purged=True)
    users = sorted({period.source_user_id for period in everything if period.participant_id == participant_id})
    report = WithdrawReport(users, codes_revoked=codes_revoked)
    sole: list[str] = []
    for user in users:
        mine = [period for period in everything if period.source_user_id == user]
        open_period = next((period for period in mine if period.is_open), None)
        if any(period.participant_id != participant_id for period in mine):
            report.shared.append(user)
            if open_period is None or open_period.participant_id != participant_id:
                continue
        else:
            sole.append(user)
        registry.end_period(user, moment, ENDED_WITHDRAWN)
        if _unregister(user, vault, api, moment):
            report.unregistered += 1
        else:
            report.failed += 1
    if delete_data and sole:
        if conn is None:
            raise ValueError("deleting data needs the database connection")
        for user in sole:
            registry.purge(user)
        sleep(settle_s)
        with exclusive(conn, wait=True):  # not while a loader run may still be writing these users' rows
            for user in sole:
                report.objects_deleted += _delete_prefix(s3, bucket, user_prefix(user))
            with conn.transaction():
                report.rows_deleted = wearable_store.delete_users(conn, SOURCE, sole)
    return report
