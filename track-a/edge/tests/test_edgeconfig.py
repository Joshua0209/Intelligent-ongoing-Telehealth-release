"""Applying and refusing the cloud's desired configuration (telehealth_edge/edgeconfig.py)."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime

import pytest

from telehealth_edge import edgeconfig
from telehealth_edge.store import Store
from telehealth_edge.uplink import next_wait_s

from .conftest import FakeClock

GOOD = {"batch_period_s": 30, "heartbeat_period_s": 20, "backfill_records_per_min": 100}


def test_before_the_first_answer_the_environment_decides(store: Store):
    applied = edgeconfig.read(store.conn)
    assert applied.config_version is None and applied.error_version is None
    assert applied.batch_period_s(60.0) == 60.0 and applied.heartbeat_period_s(45.0) == 45.0
    assert applied.backfill_records_per_min() == edgeconfig.DEFAULT_BACKFILL_RECORDS_PER_MIN


def test_a_new_valid_version_is_applied_and_kept_across_restarts(store: Store, settings, clock: FakeClock):
    assert edgeconfig.consider(store, "edge-v2", GOOD, 17, clock.now()) is True
    applied = edgeconfig.read(store.conn)
    assert (applied.config_version, applied.phase_s) == ("edge-v2", 17)
    assert (applied.batch_period_s(60.0), applied.heartbeat_period_s(60.0), applied.backfill_records_per_min()) == (30.0, 20.0, 100)

    reopened = Store.open(settings.db_path)  # what the uplink process sees
    try:
        assert edgeconfig.read(reopened.conn).config_version == "edge-v2"
    finally:
        reopened.close()


@pytest.mark.parametrize(
    "bad,reason",
    [
        ({**GOOD, "batch_period_s": 4}, "batch_period_s must be an integer from 5 to 3600"),
        ({**GOOD, "heartbeat_period_s": 3601}, "heartbeat_period_s"),
        ({**GOOD, "backfill_records_per_min": 0}, "backfill_records_per_min"),
        ({**GOOD, "batch_period_s": "30"}, "batch_period_s"),
        ({**GOOD, "batch_period_s": 30.5}, "batch_period_s"),
        ({**GOOD, "batch_period_s": True}, "batch_period_s"),
        ({"batch_period_s": 30}, "heartbeat_period_s is missing"),
        ([GOOD], "must be an object"),
        (None, "must be an object"),
    ],
)
def test_an_invalid_version_is_refused_with_its_reason_and_the_old_settings_stay(store: Store, clock: FakeClock, bad, reason: str):
    edgeconfig.consider(store, "edge-v2", GOOD, None, clock.now())
    assert edgeconfig.consider(store, "edge-v3", bad, None, clock.now()) is False
    applied = edgeconfig.read(store.conn)
    assert applied.config_version == "edge-v2" and dict(applied.settings) == GOOD
    assert applied.error_version == "edge-v3" and reason in applied.error_reason


def test_an_empty_version_is_never_applied(store: Store, clock: FakeClock) -> None:
    assert not edgeconfig.consider(store, "", GOOD, None, clock.now())
    assert edgeconfig.read(store.conn).config_version is None


def test_the_refusal_is_reported_until_another_version_is_applied(store: Store, clock: FakeClock):
    edgeconfig.consider(store, "edge-v2", {**GOOD, "batch_period_s": 1}, None, clock.now())
    assert edgeconfig.read(store.conn).error_version == "edge-v2" and edgeconfig.read(store.conn).config_version is None
    edgeconfig.consider(store, "edge-v2", {**GOOD, "batch_period_s": 1}, None, clock.now())  # asked again: still refused
    assert edgeconfig.read(store.conn).error_version == "edge-v2"
    assert edgeconfig.consider(store, "edge-v3", GOOD, None, clock.now()) is True
    applied = edgeconfig.read(store.conn)
    assert (applied.config_version, applied.error_version, applied.error_reason) == ("edge-v3", None, None)


def test_settings_the_pi_does_not_know_are_ignored_not_refused(store: Store, clock: FakeClock):
    assert edgeconfig.consider(store, "edge-v9", {**GOOD, "log_lines_per_min": 5, "something_new": {"a": 1}}, None, clock.now())
    assert dict(edgeconfig.read(store.conn).settings) == GOOD


def test_the_version_in_force_is_not_rewritten_by_the_answer_that_repeats_it(store: Store, clock: FakeClock):
    edgeconfig.consider(store, "edge-v2", GOOD, 5, clock.now())
    first = store.conn.execute("SELECT applied_at FROM edge_config").fetchone()[0]
    clock.advance(600)
    edgeconfig.consider(store, "edge-v2", {**GOOD, "batch_period_s": 99}, 5, clock.now())  # a version is immutable: ignore the body
    assert store.conn.execute("SELECT applied_at FROM edge_config").fetchone()[0] == first
    assert edgeconfig.read(store.conn).batch_period_s(0) == 30.0


# -- timing --------------------------------------------------------------------------------------


def at(second: float) -> datetime:
    return datetime.fromtimestamp(1_800_000_000 + second, UTC)  # 1_800_000_000 is a multiple of every period used here


@pytest.mark.parametrize("period,phase,now_s,expected", [(60, 7, 0, 7), (60, 7, 3, 4), (60, 7, 7.2, 59.8), (60, 67, 0, 7), (5, 3, 0, 3), (5, 3, 2.5, 5.5)])
def test_the_next_run_is_aimed_at_the_phase_of_the_period(period: int, phase: int, now_s: float, expected: float):
    assert edgeconfig.next_delay(period, phase, at(now_s), synced=True) == pytest.approx(expected)


def test_a_fleet_with_different_phases_does_not_run_at_the_same_second():
    delays = {edgeconfig.next_delay(60, phase, at(0), synced=True) for phase in (3, 17, 41, 58)}
    assert len(delays) == 4


def test_without_a_trusted_clock_or_a_phase_a_period_is_a_period():
    assert edgeconfig.next_delay(60, 7, at(3), synced=False) == 60
    assert edgeconfig.next_delay(60, None, at(3), synced=True) == 60


def test_the_uplink_waits_the_batch_period_of_the_applied_version_aimed_at_its_phase(store: Store, settings, clock: FakeClock):
    env = replace(settings, batch_interval_s=60.0)
    assert next_wait_s(store, env, clock) == 60.0  # nothing applied yet: the environment decides
    edgeconfig.consider(store, "edge-v2", GOOD, 7, clock.now())
    wait = next_wait_s(store, env, clock)
    assert 1.0 <= wait <= 30.0 and (clock.now().timestamp() + wait) % 30 == pytest.approx(7)
