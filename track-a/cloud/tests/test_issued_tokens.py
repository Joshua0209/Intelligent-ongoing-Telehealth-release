"""Issuing claim and Query API tokens: delivery to a secret instead of the terminal, expiry, and invalidation."""

from __future__ import annotations

import argparse
from datetime import UTC, datetime, timedelta

import boto3
import psycopg
import pytest
from botocore.stub import Stubber

from telehealth_cloud import admin, registry, secret_delivery
from telehealth_cloud.batch import Rejection
from telehealth_cloud.secret_delivery import DeliveryError

from .conftest import REPORTER

NOW = datetime(2026, 12, 8, 6, 0, tzinfo=UTC)


class Writer:
    """A stand-in for Secrets Manager that remembers what it was given."""

    def __init__(self, error: Exception | None = None) -> None:
        self.calls: list[tuple[str, str, str]] = []
        self.error = error

    def __call__(self, secret_id: str, value: str, description: str) -> None:
        self.calls.append((secret_id, value, description))
        if self.error is not None:
            raise self.error

    @property
    def token(self) -> str:
        return self.calls[0][1]


def run_admin(url: str, *argv: str, writer: secret_delivery.SecretWriter | None = None) -> int:
    parser = argparse.ArgumentParser()
    admin.add_commands(parser.add_subparsers(dest="command", required=True))
    args = parser.parse_args(["admin", *argv])
    return admin.run(args, url, writer) if writer is not None else admin.run(args, url)


def counts(control: psycopg.Connection) -> tuple[int, int]:
    return control.execute("SELECT (SELECT count(*) FROM claim), (SELECT count(*) FROM query_token)").fetchone()


def test_a_claim_delivered_to_a_secret_never_reaches_the_terminal(
    control_database_url: str, control: psycopg.Connection, capsys: pytest.CaptureFixture[str]
):
    writer = Writer()
    assert run_admin(control_database_url, "claim", REPORTER, "--deliver-to-secret", "t/issued/c1", writer=writer) == 0

    shown = capsys.readouterr()
    ((secret_id, token, description),) = writer.calls
    assert secret_id == "t/issued/c1" and REPORTER in description
    assert token not in shown.out + shown.err + description
    assert REPORTER in shown.out and "t/issued/c1" in shown.out
    assert control.execute("SELECT token_hash FROM claim").fetchone() == (registry.hash_token(token),)


def test_a_query_token_delivered_to_a_secret_never_reaches_the_terminal(
    control_database_url: str, control: psycopg.Connection, capsys: pytest.CaptureFixture[str]
):
    writer = Writer()
    argv = ("issue-query-token", "t1", "--label", "ci", "--deliver-to-secret", "t/issued/q1")
    assert run_admin(control_database_url, *argv, writer=writer) == 0

    shown = capsys.readouterr()
    ((secret_id, token, description),) = writer.calls
    assert secret_id == "t/issued/q1"
    assert token not in shown.out + shown.err + description
    (token_id,) = control.execute("SELECT token_id FROM query_token WHERE token_hash = %s", (registry.hash_token(token),)).fetchone()
    assert f"token_id: {token_id}" in shown.out and "t/issued/q1" in shown.out and "expires" in shown.out


def test_a_token_that_could_not_be_delivered_is_not_left_usable(
    control_database_url: str, control: psycopg.Connection, capsys: pytest.CaptureFixture[str]
):
    for argv in (("claim", REPORTER), ("issue-query-token", "t1", "--label", "ci")):
        writer = Writer(DeliveryError("Secrets Manager refused 'x': ResourceExistsException"))
        assert run_admin(control_database_url, *argv, "--deliver-to-secret", "x", writer=writer) == 1
        shown = capsys.readouterr()
        assert "ResourceExistsException" in shown.out
        assert writer.token not in shown.out + shown.err
    assert counts(control) == (0, 0)


def test_no_database_lock_is_held_while_the_secret_is_written(
    control_database_url: str, control: psycopg.Connection, capsys: pytest.CaptureFixture[str]
):
    """`disable-reporter` is the incident response: a slow Secrets Manager call must not delay it. The writer disables
    the reporter from another connection with a short lock timeout, which fails if `claim` holds a lock on the row."""

    def disable_meanwhile(secret_id: str, value: str, description: str) -> None:
        with psycopg.connect(control_database_url, autocommit=True) as other:
            other.execute("SET lock_timeout = '1s'")
            registry.disable_reporter(other, REPORTER)

    assert run_admin(control_database_url, "claim", REPORTER, "--deliver-to-secret", "t/issued/late", writer=disable_meanwhile) == 1

    shown = capsys.readouterr().out
    assert "is disabled" in shown and "t/issued/late" in shown and "delete that secret" in shown  # where the orphan is
    assert counts(control) == (0, 0)  # re-checked after delivery: no usable token for a reporter disabled in between


def test_a_failed_registration_after_delivery_leaves_no_usable_token_and_names_the_secret(
    control_database_url: str, control: psycopg.Connection, capsys: pytest.CaptureFixture[str]
):
    writer = Writer()
    argv = ("issue-query-token", "t1", "--label", "x" * 200, "--deliver-to-secret", "t/issued/orphan")  # the table refuses the label
    assert run_admin(control_database_url, *argv, writer=writer) == 1

    shown = capsys.readouterr()
    assert "t/issued/orphan" in shown.out and "delete that secret" in shown.out
    assert writer.token not in shown.out + shown.err
    assert counts(control) == (0, 0)


def test_a_typo_is_refused_before_any_secret_exists(control_database_url: str, control: psycopg.Connection):
    writer = Writer()
    assert run_admin(control_database_url, "claim", "nobody", "--deliver-to-secret", "t/issued/a", writer=writer) == 1
    assert run_admin(control_database_url, "issue-query-token", "nobody", "--label", "x", "--deliver-to-secret", "t/issued/b", writer=writer) == 1
    control.execute("UPDATE reporter SET status = 'disabled'")
    assert run_admin(control_database_url, "claim", REPORTER, "--deliver-to-secret", "t/issued/c", writer=writer) == 1
    assert writer.calls == []


def test_where_stdout_is_a_log_a_token_can_only_leave_through_a_secret(
    control_database_url: str, control: psycopg.Connection, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv(admin.SECRET_ONLY_ENV, "1")
    for argv in (("claim", REPORTER), ("issue-query-token", "t1", "--label", "ci")):
        writer = Writer()
        assert run_admin(control_database_url, *argv, writer=writer) == 1
        assert "--deliver-to-secret" in capsys.readouterr().out
        assert writer.calls == []
    assert counts(control) == (0, 0)  # refused before any token existed

    assert run_admin(control_database_url, "claim", REPORTER, "--deliver-to-secret", "t/issued/c", writer=Writer()) == 0


def test_locally_the_token_is_still_printed_once(
    control_database_url: str, control: psycopg.Connection, capsys: pytest.CaptureFixture[str]
):
    writer = Writer()
    assert run_admin(control_database_url, "claim", REPORTER, writer=writer) == 0
    assert run_admin(control_database_url, "issue-query-token", "t1", "--label", "ci", writer=writer) == 0
    assert writer.calls == []
    printed = [line.split(": ", 1)[1] for line in capsys.readouterr().out.splitlines() if line.startswith(("claim_token: ", "query_token: "))]
    stored = [control.execute("SELECT token_hash FROM claim").fetchone()[0], control.execute("SELECT token_hash FROM query_token").fetchone()[0]]
    assert [registry.hash_token(token) for token in printed] == stored


def test_the_real_writer_creates_a_secret_and_reports_only_a_code_and_request_id_on_error(monkeypatch: pytest.MonkeyPatch):
    client = boto3.client("secretsmanager", region_name="ap-east-2", aws_access_key_id="x", aws_secret_access_key="y")
    token = "the-token-value"
    params = {"Name": "t/issued/a", "SecretString": token, "Description": "d"}
    monkeypatch.setattr(boto3, "client", lambda *_args, **_kwargs: client)
    with Stubber(client) as stub:
        stub.add_response("create_secret", {"ARN": "arn:aws:secretsmanager:ap-east-2:1:secret:t-abc"}, params)
        stub.add_client_error(
            "create_secret", "ResourceExistsException", "free-form text from the service", expected_params=params,
            response_meta={"RequestId": "req-123"},
        )
        secret_delivery.put_secret("t/issued/a", token, "d")
        with pytest.raises(DeliveryError) as refused:
            secret_delivery.put_secret("t/issued/a", token, "d")
    message = str(refused.value)
    assert "ResourceExistsException" in message and "req-123" in message and "t/issued/a" in message
    assert token not in message and "free-form" not in message  # the service's own wording is not copied into the log


@pytest.mark.parametrize(
    ("argv", "days"), [((), 90), (("--ttl-days", "7"), 7), (("--ttl-days", "0.5"), 0.5), (("--ttl-days", "365"), 365)]
)
def test_a_query_token_expires_after_its_ttl(
    control_database_url: str, control: psycopg.Connection, argv: tuple[str, ...], days: float
):
    assert run_admin(control_database_url, "issue-query-token", "t1", "--label", "ci", *argv, writer=Writer()) == 0
    created, expires = control.execute("SELECT created_at, expires_at FROM query_token").fetchone()
    assert expires - created == timedelta(days=days)


@pytest.mark.parametrize("days", ["0", "-1", "366", "nan", "inf"])
def test_a_query_token_ttl_must_be_positive_and_bounded(control_database_url: str, control: psycopg.Connection, days: str):
    assert run_admin(control_database_url, "issue-query-token", "t1", "--label", "ci", "--ttl-days", days, writer=Writer()) == 1
    assert counts(control) == (0, 0)


def test_the_registry_and_the_table_refuse_a_token_without_a_future_expiry(control: psycopg.Connection):
    with pytest.raises(ValueError, match="between 0 and"):
        registry.create_query_token(control, "t1", "x", NOW, timedelta(0))
    with pytest.raises(ValueError, match="between 0 and"):
        registry.create_query_token(control, "t1", "x", NOW, timedelta(days=registry.MAX_QUERY_TOKEN_TTL_DAYS + 1))
    with pytest.raises(psycopg.errors.CheckViolation):  # the table holds the rule, not only the function
        control.execute(
            "INSERT INTO query_token (tenant_id, label, token_hash, created_at, expires_at) VALUES ('t1', 'x', 'h', %s, %s)",
            (NOW, NOW),
        )
    token_id, _ = registry.create_query_token(control, "t1", "x", NOW)
    expires = control.execute("SELECT expires_at FROM query_token WHERE token_id = %s", (token_id,)).fetchone()
    assert expires == (NOW + registry.DEFAULT_QUERY_TOKEN_TTL,)


def test_the_token_list_shows_state_and_never_a_token(
    control_database_url: str, control: psycopg.Connection, capsys: pytest.CaptureFixture[str]
):
    now = datetime.now(UTC)
    _, expired = registry.create_query_token(control, "t1", "old", now - timedelta(days=200), timedelta(days=30))
    revoked_id, revoked = registry.create_query_token(control, "t1", "gone", now)
    registry.revoke_query_token(control, revoked_id, now)
    _, active = registry.create_query_token(control, "t1", "live", now)

    assert run_admin(control_database_url, "list-query-tokens") == 0
    listing = capsys.readouterr().out
    lines = listing.splitlines()
    assert [(line.split()[1], line.split()[3]) for line in lines] == [
        ("[expired]", "label=old"), ("[revoked]", "label=gone"), ("[active]", "label=live")
    ]
    assert not any(token in listing for token in (expired, revoked, active))


def test_revoking_claims_expires_the_unused_ones_and_leaves_the_rest(
    control_database_url: str, control: psycopg.Connection, capsys: pytest.CaptureFixture[str]
):
    now = datetime.now(UTC)
    day = timedelta(hours=24)
    unused = [registry.create_claim(control, REPORTER, now, day) for _ in range(2)]
    spent = registry.create_claim(control, REPORTER, now, day)
    control.execute("UPDATE claim SET used_at = %s WHERE token_hash = %s", (now, registry.hash_token(spent)))
    registry.create_claim(control, REPORTER, now - 3 * day, day)  # lapsed on its own: not counted
    control.execute("INSERT INTO reporter (reporter_id, tenant_id) VALUES ('rp-2', 't1')")
    other = registry.create_claim(control, "rp-2", now, day)

    assert run_admin(control_database_url, "revoke-claims", REPORTER) == 0
    assert "expired 2 unused claim(s)" in capsys.readouterr().out

    for token in unused:
        with pytest.raises(Rejection) as refused:
            registry.redeem_claim(control, token, datetime.now(UTC), REPORTER, lambda _: pytest.fail("a revoked claim must not be redeemed"))
        assert refused.value.reason == "claim_expired"
    (used_at,) = control.execute("SELECT used_at FROM claim WHERE token_hash = %s", (registry.hash_token(spent),)).fetchone()
    assert used_at == now  # a spent claim keeps its record
    (other_expiry,) = control.execute("SELECT expires_at FROM claim WHERE token_hash = %s", (registry.hash_token(other),)).fetchone()
    assert other_expiry > datetime.now(UTC)  # another reporter's claim is untouched

    assert run_admin(control_database_url, "revoke-claims", REPORTER) == 0
    assert "expired 0 unused claim(s)" in capsys.readouterr().out
    assert run_admin(control_database_url, "revoke-claims", "nobody") == 1
