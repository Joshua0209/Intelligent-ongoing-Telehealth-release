"""The operator's registrations and the `admin` command line."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

import psycopg
import pytest

from telehealth_cloud import registry
from telehealth_cloud.cli import main

from .conftest import REGISTERED_SINCE, REPORTER

WHEN = datetime(2026, 12, 8, tzinfo=UTC)


def test_a_device_has_one_open_assignment_and_ending_it_keeps_the_row(control: psycopg.Connection):
    control.execute("INSERT INTO reporter (reporter_id, tenant_id, status) VALUES ('rp-2', 't1', 'active')")
    with pytest.raises(ValueError, match="overlaps"):
        registry.assign(control, "rp-2", "uno-1", "dep-2", WHEN)  # uno-1 is already open under rp-1

    registry.end_assignment(control, "uno-1", WHEN)
    registry.assign(control, "rp-2", "uno-1", "dep-2", WHEN)  # reassignment: starts when the old one ended
    rows = control.execute("SELECT reporter_id, deployment_id, valid_to IS NULL FROM assignment WHERE device_id = 'uno-1' ORDER BY assignment_id").fetchall()
    assert rows == [(REPORTER, "dep-1", False), ("rp-2", "dep-2", True)]


def test_the_periods_of_one_device_never_overlap_even_in_the_past(control: psycopg.Connection):
    control.execute("INSERT INTO reporter (reporter_id, tenant_id, status) VALUES ('rp-2', 't1', 'active')")
    registry.end_assignment(control, "uno-1", WHEN)  # rp-1 reported it from 2026-11-01 until WHEN
    with pytest.raises(ValueError, match="overlaps"):
        registry.assign(control, "rp-2", "uno-1", "dep-2", WHEN - timedelta(days=1))  # the last day would belong to two Pis

    insert = (
        "INSERT INTO assignment (reporter_id, device_id, deployment_id, valid_from, valid_to)"
        " VALUES ('rp-2', 'uno-1', 'dep-2', %s, %s)"
    )
    with pytest.raises(psycopg.errors.ExclusionViolation):  # the database holds the rule, not only `assign`
        control.execute(insert, (REGISTERED_SINCE - timedelta(days=1), REGISTERED_SINCE + timedelta(days=1)))
    control.execute(insert, (REGISTERED_SINCE - timedelta(days=10), REGISTERED_SINCE))  # ends where the other starts: no overlap


def test_an_assignment_must_stay_inside_one_tenant(control: psycopg.Connection):
    control.execute("INSERT INTO tenant VALUES ('t2', 'Other')")
    control.execute("INSERT INTO device VALUES ('uno-x', 't2')")
    with pytest.raises(ValueError, match="one tenant"):
        registry.assign(control, REPORTER, "uno-x", "dep-1", WHEN)


def test_ending_an_assignment_that_is_not_open_is_an_error(control: psycopg.Connection):
    with pytest.raises(ValueError, match="no open assignment"):
        registry.end_assignment(control, "uno-2", WHEN)


def test_the_admin_command_line_registers_a_reporter_and_prints_a_claim_once(control_database_url: str, control, capsys):
    control.execute("TRUNCATE reporter_certificate, claim, assignment, device, reporter, deployment, tenant CASCADE")

    def admin(*args: str) -> int:
        return main(["--control-database-url", control_database_url, "admin", *args])

    steps = [
        ("add-tenant", "t9", "--name", "Nine"),
        ("add-deployment", "d9", "--tenant", "t9", "--name", "Nine home"),
        ("add-device", "u9", "--tenant", "t9"),
        ("add-reporter", "r9", "--tenant", "t9"),
        ("assign", "--reporter", "r9", "--device", "u9", "--deployment", "d9", "--from", "2026-12-01T00:00:00Z"),
    ]
    assert [admin(*step) for step in steps] == [0] * len(steps)

    capsys.readouterr()
    assert admin("claim", "r9", "--ttl-hours", "2") == 0
    token = re.search(r"claim_token: (\S+)", capsys.readouterr().out).group(1)
    stored, expires, created = control.execute("SELECT token_hash, expires_at, created_at FROM claim").fetchone()
    assert stored == registry.hash_token(token)
    assert expires - created == timedelta(hours=2)

    assert admin("disable-reporter", "r9") == 0
    assert control.execute("SELECT status FROM reporter").fetchone() == ("disabled",)
    assert admin("claim", "r9") == 1  # refused for a disabled reporter
    assert admin("claim", "nobody") == 1
    assert admin("add-tenant", "t9", "--name", "again") == 1  # duplicate
