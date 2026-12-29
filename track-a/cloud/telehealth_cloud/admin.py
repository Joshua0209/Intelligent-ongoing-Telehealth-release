"""`telehealth-cloud admin ...`: the operator's registrations, run against the control store.

A UNO, a deployment and a Pi are registered by hand; nothing here is reachable from the network.
`claim` prints the pairing token once. Only its hash is stored, so a lost token means a new claim.

`claim` and `issue-query-token` take `--deliver-to-secret <id>`: the token then goes into a new AWS Secrets Manager
secret and the command prints where it is, never the token. The AWS `admin` task's output is a CloudWatch log, so there
the option is mandatory (`TELEHEALTH_TOKENS_TO_SECRET_ONLY`); the local stack prints to the terminal.
"""

from __future__ import annotations

import argparse
import os
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import TypeVar

import psycopg

from telehealth_cloud import deviceconfig, registry
from telehealth_cloud.secret_delivery import DeliveryError, SecretWriter, put_secret

DEFAULT_CLAIM_TTL_HOURS = 24.0
DEFAULT_QUERY_TOKEN_TTL_DAYS = registry.DEFAULT_QUERY_TOKEN_TTL.days
# Set on the AWS `admin` task: there stdout is a log group, so a token may only leave through a secret.
SECRET_ONLY_ENV = "TELEHEALTH_TOKENS_TO_SECRET_ONLY"

_T = TypeVar("_T")


def add_commands(commands: argparse._SubParsersAction) -> None:  # noqa: SLF001 - argparse has no public name for it
    admin = commands.add_parser("admin", help="register tenants, deployments, reporters, devices and claims")
    sub = admin.add_subparsers(dest="admin_command", required=True)

    tenant = sub.add_parser("add-tenant")
    tenant.add_argument("tenant_id")
    tenant.add_argument("--name", required=True)

    deployment = sub.add_parser("add-deployment")
    deployment.add_argument("deployment_id")
    deployment.add_argument("--tenant", required=True)
    deployment.add_argument("--name", required=True)

    device = sub.add_parser("add-device", help="register a UNO")
    device.add_argument("device_id")
    device.add_argument("--tenant", required=True)

    reporter = sub.add_parser("add-reporter", help="register a Pi; it stays pending until its claim is redeemed")
    reporter.add_argument("reporter_id")
    reporter.add_argument("--tenant", required=True)
    reporter.add_argument("--group", help="tag for rolling out configuration in groups")

    assign = sub.add_parser("assign", help="bind a device to a reporter and a deployment from now on")
    assign.add_argument("--reporter", required=True)
    assign.add_argument("--device", required=True)
    assign.add_argument("--deployment", required=True)
    assign.add_argument("--from", dest="valid_from", type=_instant, help="UTC start, default: now")

    end = sub.add_parser("end-assignment", help="close a device's open assignment (its past records stay valid)")
    end.add_argument("--device", required=True)
    end.add_argument("--at", type=_instant, help="UTC end, default: now")

    claim = sub.add_parser("claim", help="create a one-time pairing token for a reporter and print it")
    claim.add_argument("reporter_id")
    claim.add_argument("--ttl-hours", type=float, default=DEFAULT_CLAIM_TTL_HOURS)
    _add_delivery_option(claim)

    revoke_claims = sub.add_parser(
        "revoke-claims", help="expire every unused pairing token of a reporter (the reporter itself is untouched)"
    )
    revoke_claims.add_argument("reporter_id")

    group = sub.add_parser("set-group", help="tag a reporter so a configuration can be rolled out to the group first")
    group.add_argument("reporter_id")
    group.add_argument("tag", nargs="?", help="omit to clear the tag")

    config = sub.add_parser("add-config", help="create an immutable configuration version for the Pis")
    config.add_argument("config_version")
    config.add_argument(
        "--setting", action="append", default=[], metavar="NAME=VALUE",
        help="every setting is required: " + ", ".join(deviceconfig.SETTING_BOUNDS),
    )

    push = sub.add_parser("assign-config", help="make a version the desired one for a reporter, a group or everyone else")
    push.add_argument("config_version")
    scope = push.add_mutually_exclusive_group(required=True)
    scope.add_argument("--reporter")
    scope.add_argument("--group")
    scope.add_argument("--default", action="store_true")

    status = sub.add_parser("status", help="show each reporter's last heartbeat, configuration convergence and backfill requests")
    status.add_argument("--reporter")

    disable = sub.add_parser("disable-reporter", help="revoke: its certificates stop working within the cache time")
    disable.add_argument("reporter_id")

    query_token = sub.add_parser(
        "issue-query-token", help="create an expiring read-only token for the Query API, scoped to one tenant, and print it"
    )
    query_token.add_argument("tenant_id")
    query_token.add_argument("--label", required=True)
    query_token.add_argument(
        "--ttl-days", type=float, default=DEFAULT_QUERY_TOKEN_TTL_DAYS,
        help=f"lifetime in days, up to {registry.MAX_QUERY_TOKEN_TTL_DAYS} (default {DEFAULT_QUERY_TOKEN_TTL_DAYS})",
    )
    _add_delivery_option(query_token)

    revoke_token = sub.add_parser(
        "revoke-query-token", help="revoke a Query API token: it is refused from the next request"
    )
    revoke_token.add_argument("token_id", type=int)

    sub.add_parser("list-query-tokens", help="list Query API tokens (id, tenant, label, expiry, state); never the tokens")


def _add_delivery_option(command: argparse.ArgumentParser) -> None:
    command.add_argument(
        "--deliver-to-secret", metavar="SECRET_ID",
        help="write the token into a new AWS Secrets Manager secret with this name and print only the name"
        f" (required when {SECRET_ONLY_ENV} is set, as on the AWS admin task)",
    )


def run(args: argparse.Namespace, control_database_url: str, secret_writer: SecretWriter = put_secret) -> int:
    """`secret_writer` is where `--deliver-to-secret` sends a token; tests pass their own."""
    now = datetime.now(UTC)
    try:
        with psycopg.connect(control_database_url, autocommit=True) as conn:
            match args.admin_command:
                case "add-tenant":
                    registry.create_tenant(conn, args.tenant_id, args.name)
                case "add-deployment":
                    registry.create_deployment(conn, args.deployment_id, args.tenant, args.name)
                case "add-device":
                    registry.create_device(conn, args.device_id, args.tenant)
                case "add-reporter":
                    registry.create_reporter(conn, args.reporter_id, args.tenant, args.group)
                case "assign":
                    registry.assign(conn, args.reporter, args.device, args.deployment, args.valid_from or now)
                case "end-assignment":
                    registry.end_assignment(conn, args.device, args.at or now)
                case "claim":
                    _issue_claim(conn, args, now, secret_writer)
                    return 0
                case "revoke-claims":
                    count = registry.revoke_claims(conn, args.reporter_id, now)
                    print(f"expired {count} unused claim(s) of {args.reporter_id}")
                    return 0
                case "issue-query-token":
                    _issue_query_token(conn, args, now, secret_writer)
                    return 0
                case "revoke-query-token":
                    registry.revoke_query_token(conn, args.token_id, now)
                case "list-query-tokens":
                    _print_query_tokens(conn, now)
                    return 0
                case "set-group":
                    registry.set_group(conn, args.reporter_id, args.tag)
                case "add-config":
                    deviceconfig.create(conn, args.config_version, _settings(args.setting))
                case "assign-config":
                    scope, target = ("reporter", args.reporter) if args.reporter else ("group", args.group) if args.group else ("default", "")
                    deviceconfig.assign(conn, scope, target, args.config_version)
                case "status":
                    _print_status(conn, args.reporter, now)
                    return 0
                case "disable-reporter":
                    registry.disable_reporter(conn, args.reporter_id)
    except (ValueError, DeliveryError, psycopg.errors.IntegrityError) as error:
        print(f"error: {error}")
        return 1
    print("ok")
    return 0


def _delivery_target(args: argparse.Namespace) -> str | None:
    """The secret to deliver to, or `None` to print. Refused before any token exists when this environment may not print."""
    if args.deliver_to_secret is None and os.environ.get(SECRET_ONLY_ENV):
        raise ValueError("this environment delivers tokens to AWS Secrets Manager only: pass --deliver-to-secret <id>")
    return args.deliver_to_secret


def _issue_claim(conn: psycopg.Connection, args: argparse.Namespace, now: datetime, writer: SecretWriter) -> None:
    if not args.ttl_hours > 0:
        raise ValueError("--ttl-hours must be positive")
    secret_id = _delivery_target(args)
    if secret_id is not None:
        registry.check_claimable(conn, args.reporter_id)  # an early answer to a typo, before a secret exists
    token = registry.new_token()
    _deliver(writer, secret_id, token, f"pairing claim for reporter {args.reporter_id}")
    _registered(
        secret_id, lambda: registry.create_claim(conn, args.reporter_id, now, timedelta(hours=args.ttl_hours), token)
    )
    print(f"reporter_id: {args.reporter_id}")
    _print_token("claim_token", token, secret_id)
    print(f"valid for {args.ttl_hours:g} h; only its hash is stored")


def _issue_query_token(conn: psycopg.Connection, args: argparse.Namespace, now: datetime, writer: SecretWriter) -> None:
    if not 0 < args.ttl_days <= registry.MAX_QUERY_TOKEN_TTL_DAYS:  # not nan, not inf: the comparison fails for both
        raise ValueError(f"--ttl-days must be above 0 and at most {registry.MAX_QUERY_TOKEN_TTL_DAYS}")
    ttl = timedelta(days=args.ttl_days)
    secret_id = _delivery_target(args)
    if secret_id is not None:
        registry.check_tenant(conn, args.tenant_id)
    token = registry.new_token()
    # The secret is written first and holds the only copy; the AWS call is never inside a database transaction, so a
    # slow or retried call cannot hold a lock (`create_claim` share-locks the reporter) that `disable-reporter` waits for.
    # The token is usable only once its hash is stored, so a token is never live without a secret to find it in.
    description = f"Query API token for tenant {args.tenant_id}, label {args.label}"
    _deliver(writer, secret_id, token, description)
    token_id, _ = _registered(
        secret_id, lambda: registry.create_query_token(conn, args.tenant_id, args.label, now, ttl, token)
    )
    print(f"token_id: {token_id}")
    _print_token("query_token", token, secret_id)
    print(f"expires {now + ttl:%Y-%m-%d %H:%M} UTC; only its hash is stored")


def _deliver(writer: SecretWriter, secret_id: str | None, token: str, description: str) -> None:
    if secret_id is not None:
        writer(secret_id, token, description)


def _registered(secret_id: str | None, register: Callable[[], _T]) -> _T:
    """Store the token's hash. When that fails after the token was written to `secret_id`, say where it is: the
    secret holds a token that is not in the database, which no request can use, and the operator deletes it. The
    admin role cannot delete secrets, so the task cannot clean up after itself."""
    try:
        return register()
    except (ValueError, psycopg.Error) as error:
        if secret_id is None:
            raise
        raise ValueError(
            f"{error}; the token was already written to secret {secret_id} but is not registered and cannot be used:"
            " delete that secret"
        ) from error


def _print_token(name: str, token: str, secret_id: str | None) -> None:
    """The only place a token reaches stdout, and only when it was not delivered to a secret."""
    if secret_id is None:
        print(f"{name}: {token}\nshown once")
    else:
        print(f"{name}: in the SecretString of secret {secret_id}; read it, then delete the secret")


def _instant(text: str) -> datetime:
    moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if moment.tzinfo is None:
        raise argparse.ArgumentTypeError(f"{text!r} needs a UTC offset or Z")
    return moment.astimezone(UTC)


def _settings(pairs: list[str]) -> dict[str, int]:
    """`NAME=VALUE` options as settings; the values are integers, and the rest is checked by `deviceconfig`."""
    settings: dict[str, int] = {}
    for pair in pairs:
        name, separator, value = pair.partition("=")
        if not separator or not value.lstrip("-").isdigit():
            raise ValueError(f"expected NAME=INTEGER, got {pair!r}")
        settings[name] = int(value)
    return settings


def _plain(value: object) -> str:
    """`value` as text that cannot drive the operator's terminal. A heartbeat's versions, reasons and stream ids come
    from a Pi, and an escape sequence or a line break in one would be played or forged on the screen by `status`:
    every character that does not print is written as a backslash escape."""
    return "".join(ch if ch.isprintable() else ch.encode("unicode_escape").decode("ascii") for ch in str(value))


def _print_query_tokens(conn: psycopg.Connection, now: datetime) -> None:
    rows = conn.execute(
        "SELECT token_id, tenant_id, label, created_at, expires_at, revoked_at FROM query_token ORDER BY token_id"
    ).fetchall()
    for token_id, tenant_id, label, created, expires, revoked in rows:
        state = "revoked" if revoked is not None else "expired" if expires <= now else "active"
        print(f"{token_id} [{state}] tenant={_plain(tenant_id)} label={_plain(label)} created {created:%Y-%m-%d} expires {expires:%Y-%m-%d}")


def _print_status(conn: psycopg.Connection, reporter_id: str | None, now: datetime) -> None:
    reporters = conn.execute(
        "SELECT r.reporter_id, r.status, r.group_tag, p.last_seen_at, p.applied_config_version, p.config_error,"
        "       p.pending_batches, p.edge_version, p.certificate_not_after"
        "  FROM reporter r LEFT JOIN device_presence p USING (reporter_id)"
        " WHERE %(reporter)s::text IS NULL OR r.reporter_id = %(reporter)s ORDER BY r.reporter_id",
        {"reporter": reporter_id},
    ).fetchall()
    if reporter_id is not None and not reporters:
        raise ValueError(f"unknown reporter {reporter_id!r}")
    for reporter, status, group_tag, seen, applied, error, pending, edge_version, not_after in reporters:
        desired, _ = deviceconfig.resolve(conn, reporter)
        convergence = "converged" if applied == desired else "not converged"
        print(f"{_plain(reporter)} [{_plain(status)}] group={_plain(group_tag or '-')}")
        if seen is None:
            print("  no heartbeat yet")
            print(f"  desired {_plain(desired)}")
        else:
            print(f"  last heartbeat {(now - seen).total_seconds():.0f} s ago, edge {_plain(edge_version)}, {pending} batches pending")
            print(f"  desired {_plain(desired)}, applied {_plain(applied or '-')}: {convergence}")
            if error:
                print(f"  refused {_plain(error['config_version'])}: {_plain(error['reason'])}")
            if not_after:
                print(f"  certificate valid until {not_after:%Y-%m-%d %H:%M} UTC")
    requests = conn.execute(
        "SELECT request_id, reporter_id, device_id, deployment_id, stream_id, from_seq, to_seq, edge_count, cloud_count,"
        "       state, outcome, edge_state, edge_resent"
        "  FROM backfill_request WHERE %(reporter)s::text IS NULL OR reporter_id = %(reporter)s"
        " ORDER BY request_id DESC LIMIT 20",
        {"reporter": reporter_id},
    ).fetchall()
    for rid, reporter, device, deployment, stream, first, last, edge_count, cloud_count, state, outcome, edge_state, resent in requests:
        result = outcome or f"pi {edge_state or 'not started'}" + (f", {resent} resent" if resent is not None else "")
        where = _plain(f"{reporter}/{device}/{deployment}/{stream}")
        print(f"backfill #{rid} {where} seq {first}..{last} (pi {edge_count}, cloud {cloud_count}): {state}, {result}")
