"""Writes to the control store: the operator's registrations and the two certificate flows.

Every function takes an open connection and commits nothing itself beyond its own `transaction()`,
so callers decide the connection's lifetime. Reads for authorisation are in `authz`.
"""

from __future__ import annotations

import hashlib
import secrets
from collections.abc import Callable
from datetime import datetime, timedelta

import psycopg

from telehealth_cloud.batch import Rejection
from telehealth_cloud.ca import IssuedCertificate

TOKEN_BYTES = 32  # 256 bits: the hash is looked up directly, so the token itself must be unguessable
MAX_QUERY_TOKEN_TTL_DAYS = 365  # a token that outlives a year is a credential nobody remembers issuing
DEFAULT_QUERY_TOKEN_TTL = timedelta(days=90)


def create_tenant(conn: psycopg.Connection, tenant_id: str, name: str) -> None:
    conn.execute("INSERT INTO tenant (tenant_id, name) VALUES (%s, %s)", (tenant_id, name))


def create_deployment(conn: psycopg.Connection, deployment_id: str, tenant_id: str, name: str) -> None:
    conn.execute(
        "INSERT INTO deployment (deployment_id, tenant_id, name) VALUES (%s, %s, %s)", (deployment_id, tenant_id, name)
    )


def create_device(conn: psycopg.Connection, device_id: str, tenant_id: str) -> None:
    conn.execute("INSERT INTO device (device_id, tenant_id) VALUES (%s, %s)", (device_id, tenant_id))


def create_reporter(conn: psycopg.Connection, reporter_id: str, tenant_id: str, group_tag: str | None = None) -> None:
    conn.execute(
        "INSERT INTO reporter (reporter_id, tenant_id, group_tag) VALUES (%s, %s, %s)", (reporter_id, tenant_id, group_tag)
    )


def set_group(conn: psycopg.Connection, reporter_id: str, group_tag: str | None) -> None:
    cursor = conn.execute("UPDATE reporter SET group_tag = %s WHERE reporter_id = %s", (group_tag, reporter_id))
    if cursor.rowcount != 1:
        raise ValueError(f"unknown reporter {reporter_id!r}")


def assign(conn: psycopg.Connection, reporter_id: str, device_id: str, deployment_id: str, valid_from: datetime) -> None:
    """Open an assignment. All three must exist and belong to one tenant. A UNO reports through one Pi at a
    time: the database refuses a period that overlaps any other assignment of the device, past ones included."""
    try:
        cursor = conn.execute(
            "INSERT INTO assignment (reporter_id, device_id, deployment_id, valid_from)"
            " SELECT r.reporter_id, d.device_id, p.deployment_id, %s"
            "   FROM reporter r, device d, deployment p"
            "  WHERE r.reporter_id = %s AND d.device_id = %s AND p.deployment_id = %s"
            "    AND r.tenant_id = d.tenant_id AND d.tenant_id = p.tenant_id",
            (valid_from, reporter_id, device_id, deployment_id),
        )
    except psycopg.errors.ExclusionViolation as error:
        raise ValueError(
            f"device {device_id!r} already has an assignment that overlaps a period starting {valid_from.isoformat()}: end it first"
        ) from error
    if cursor.rowcount != 1:
        raise ValueError("the reporter, device and deployment must all exist and belong to one tenant")


def end_assignment(conn: psycopg.Connection, device_id: str, at: datetime) -> None:
    """Close the device's open assignment. The row stays: it is what lets an old backlog still be accepted."""
    cursor = conn.execute(
        "UPDATE assignment SET valid_to = %s WHERE device_id = %s AND valid_to IS NULL AND valid_from < %s",
        (at, device_id, at),
    )
    if cursor.rowcount != 1:
        raise ValueError(f"device {device_id!r} has no open assignment that started before {at.isoformat()}")


def disable_reporter(conn: psycopg.Connection, reporter_id: str) -> None:
    """Revocation. Takes effect when each service's cached answer expires (`auth_cache_ttl_s`)."""
    cursor = conn.execute("UPDATE reporter SET status = 'disabled' WHERE reporter_id = %s", (reporter_id,))
    if cursor.rowcount != 1:
        raise ValueError(f"unknown reporter {reporter_id!r}")


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def new_token() -> str:
    """A fresh unguessable token. A caller that must hand it over before it is registered (see `admin`) makes it
    here and passes it to `create_claim` or `create_query_token`."""
    return secrets.token_urlsafe(TOKEN_BYTES)


def check_claimable(conn: psycopg.Connection, reporter_id: str, *, lock: bool = False) -> None:
    """Raise unless the reporter exists and is not disabled. With `lock`, the row stays share-locked until the
    caller's transaction ends, so a `disable-reporter` waits for it: keep that transaction short."""
    row = conn.execute(
        "SELECT status FROM reporter WHERE reporter_id = %s" + (" FOR SHARE" if lock else ""), (reporter_id,)
    ).fetchone()
    if row is None:
        raise ValueError(f"unknown reporter {reporter_id!r}")
    if row[0] == "disabled":
        raise ValueError(f"reporter {reporter_id!r} is disabled")


def check_tenant(conn: psycopg.Connection, tenant_id: str) -> None:
    if conn.execute("SELECT 1 FROM tenant WHERE tenant_id = %s", (tenant_id,)).fetchone() is None:
        raise ValueError(f"unknown tenant {tenant_id!r}")


def create_claim(
    conn: psycopg.Connection, reporter_id: str, now: datetime, ttl: timedelta, token: str | None = None
) -> str:
    """A one-time pairing code for the reporter, made here unless the caller passes its own `token`. The only copy
    of the token is the return value. The reporter is re-checked under a lock in the transaction that stores the hash."""
    token = token or new_token()
    with conn.transaction():
        check_claimable(conn, reporter_id, lock=True)
        conn.execute(
            "INSERT INTO claim (reporter_id, token_hash, created_at, expires_at) VALUES (%s, %s, %s, %s)",
            (reporter_id, hash_token(token), now, now + ttl),
        )
    return token


def revoke_claims(conn: psycopg.Connection, reporter_id: str, now: datetime) -> int:
    """Expire every pairing code of the reporter that is still unused, and return how many there were. The reporter
    itself is untouched: a new `claim` pairs it. This is the answer to a claim token that was written somewhere
    it should not have been, since the token cannot be recovered to look it up, only its reporter."""
    with conn.transaction():
        if conn.execute("SELECT 1 FROM reporter WHERE reporter_id = %s", (reporter_id,)).fetchone() is None:
            raise ValueError(f"unknown reporter {reporter_id!r}")
        cursor = conn.execute(
            "UPDATE claim SET expires_at = %s WHERE reporter_id = %s AND used_at IS NULL AND expires_at > %s",
            (now, reporter_id, now),
        )
    return cursor.rowcount


def create_query_token(
    conn: psycopg.Connection,
    tenant_id: str,
    label: str,
    now: datetime,
    ttl: timedelta = DEFAULT_QUERY_TOKEN_TTL,
    token: str | None = None,
) -> tuple[int, str]:
    """A read-only token for the Query API, scoped to one tenant, valid for `ttl`; made here unless the caller passes
    its own `token`. The only copy of the token is the return value. Every token expires, so a token nobody revoked
    or remembers stops working on its own."""
    if not timedelta(0) < ttl <= timedelta(days=MAX_QUERY_TOKEN_TTL_DAYS):
        raise ValueError(f"a query token lives between 0 and {MAX_QUERY_TOKEN_TTL_DAYS} days")
    token = token or new_token()
    row = conn.execute(
        "INSERT INTO query_token (tenant_id, label, token_hash, created_at, expires_at)"
        " VALUES (%s, %s, %s, %s, %s) RETURNING token_id",
        (tenant_id, label, hash_token(token), now, now + ttl),
    ).fetchone()
    return row[0], token


def revoke_query_token(conn: psycopg.Connection, token_id: int, now: datetime) -> None:
    """Applies to every authorisation lookup that starts after this commits. A request the service already
    authorised keeps running; the service caches no answers, so nothing else outlives the revoke."""
    cursor = conn.execute(
        "UPDATE query_token SET revoked_at = %s WHERE token_id = %s AND revoked_at IS NULL", (now, token_id)
    )
    if cursor.rowcount != 1:
        raise ValueError(f"unknown or already revoked query token {token_id}")


def redeem_claim(
    conn: psycopg.Connection,
    token: str,
    now: datetime,
    common_name: str,
    issue: Callable[[str], IssuedCertificate],
) -> tuple[str, IssuedCertificate]:
    """Exchange a claim for a certificate, once.

    The claim row is locked for the whole exchange, so two redemptions of one token cannot both pass.
    Spending the claim, recording the certificate and activating the reporter are one transaction with the
    CA call inside it: when the CA fails, the claim is still unspent and the Pi can try again. A certificate
    the CA issued but this transaction lost is not in the registry, so Ingest never accepts it."""
    with conn.transaction():
        row = conn.execute(
            "SELECT c.claim_id, c.reporter_id, c.expires_at, c.used_at, r.status"
            "  FROM claim c JOIN reporter r USING (reporter_id) WHERE c.token_hash = %s FOR UPDATE OF c",
            (hash_token(token),),
        ).fetchone()
        if row is None:
            raise Rejection(403, "claim_unknown", "no such claim")
        claim_id, reporter_id, expires_at, used_at, status = row
        if used_at is not None:
            raise Rejection(403, "claim_used", "this claim was already redeemed")
        if expires_at <= now:
            raise Rejection(403, "claim_expired", f"this claim expired at {expires_at.isoformat()}")
        if status == "disabled":
            raise Rejection(403, "reporter_disabled", f"reporter {reporter_id!r} is disabled")
        if common_name != reporter_id:
            raise Rejection(422, "csr_subject_mismatch", "the CSR's common name must be the reporter id of the claim")
        issued = issue(reporter_id)
        conn.execute("UPDATE claim SET used_at = %s WHERE claim_id = %s", (now, claim_id))
        _record_certificate(conn, reporter_id, issued, now, claim_id)
        conn.execute("UPDATE reporter SET status = 'active' WHERE reporter_id = %s AND status = 'pending'", (reporter_id,))
    return reporter_id, issued


def record_renewal(conn: psycopg.Connection, reporter_id: str, issued: IssuedCertificate, now: datetime) -> None:
    with conn.transaction():
        _record_certificate(conn, reporter_id, issued, now, None)


def _record_certificate(
    conn: psycopg.Connection, reporter_id: str, issued: IssuedCertificate, now: datetime, claim_id: int | None
) -> None:
    conn.execute(
        "INSERT INTO reporter_certificate (serial, reporter_id, not_before, not_after, issued_at, claim_id)"
        " VALUES (%s, %s, %s, %s, %s, %s)",
        (issued.serial, reporter_id, issued.not_before, issued.not_after, now, claim_id),
    )
