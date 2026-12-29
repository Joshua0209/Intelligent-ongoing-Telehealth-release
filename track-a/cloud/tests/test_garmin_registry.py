from __future__ import annotations

from types import SimpleNamespace

import pytest

from telehealth_cloud.garmin_registry import (
    ENDED_DEREGISTERED,
    ENDED_PERMISSION,
    AlreadyLinked,
    CodeRejected,
    FlowState,
    LinkRegistry,
    hash_code,
)

from .garmin_support import OTHER_USER, T0, USER, Clock


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def registry(wearable_table, clock: Clock) -> LinkRegistry:
    return LinkRegistry(wearable_table, clock=clock)


def enroll(registry: LinkRegistry, user: str = USER, participant: str = "p1") -> None:
    registry.enroll(user, hash_code(registry.issue_code(participant, "dep-1", 3600)))


def test_a_code_enrolls_one_garmin_user_once(registry: LinkRegistry):
    code = registry.issue_code("p1", "dep-1", 3600)

    period, created = registry.enroll(USER, hash_code(code))
    assert created and (period.participant_id, period.deployment_id, period.valid_from) == ("p1", "dep-1", T0)
    assert period.is_open

    with pytest.raises(CodeRejected):
        registry.enroll(OTHER_USER, hash_code(code))
    assert registry.periods(OTHER_USER) == ()


def test_codes_ignore_case_spaces_and_hyphens(registry: LinkRegistry):
    code = registry.issue_code("p1", "dep-1", 3600)

    assert registry.check_code(hash_code(code.lower().replace("-", " "))) is not None


def test_an_expired_code_is_refused(registry: LinkRegistry, clock: Clock):
    code = registry.issue_code("p1", "dep-1", 3600)
    clock.now += 3601

    assert registry.check_code(hash_code(code)) is None
    with pytest.raises(CodeRejected):
        registry.enroll(USER, hash_code(code))


def test_authorizing_again_with_the_same_participants_code_changes_nothing(registry: LinkRegistry):
    enroll(registry)
    second = registry.issue_code("p1", "dep-1", 3600)

    period, created = registry.enroll(USER, hash_code(second))

    assert not created and period.is_open
    assert len(registry.periods(USER)) == 1
    assert registry.check_code(hash_code(second)) is not None  # not used up


def test_a_user_linked_to_one_participant_cannot_be_enrolled_for_another(registry: LinkRegistry):
    enroll(registry, participant="p1")
    other = registry.issue_code("p2", "dep-1", 3600)

    with pytest.raises(AlreadyLinked):
        registry.enroll(USER, hash_code(other))

    assert [period.participant_id for period in registry.periods(USER)] == ["p1"]
    assert registry.check_code(hash_code(other)) is not None


def test_losing_a_race_to_open_a_period_does_not_open_a_second_one(wearable_table, clock: Clock):
    first, second = LinkRegistry(wearable_table, clock=clock), LinkRegistry(wearable_table, clock=clock)
    code_a, code_b = first.issue_code("p1", "dep-1", 3600), first.issue_code("p2", "dep-1", 3600)
    commit = first._client.transact_write_items
    raced: list[bool] = []

    def commit_after_the_other_writer_won(**kwargs):
        if not raced:
            raced.append(True)
            second.enroll(USER, hash_code(code_b))
        return commit(**kwargs)

    first._client = SimpleNamespace(transact_write_items=commit_after_the_other_writer_won)

    with pytest.raises(AlreadyLinked):
        first.enroll(USER, hash_code(code_a))

    periods = second.periods(USER)
    assert [(period.participant_id, period.is_open) for period in periods] == [("p2", True)]


def test_ending_is_idempotent_and_a_new_period_starts_after_it(registry: LinkRegistry, clock: Clock):
    enroll(registry)
    clock.now = T0 + 100

    ended = registry.end_period(USER, T0 + 50, ENDED_DEREGISTERED)
    assert ended is not None and ended.valid_to == T0 + 50
    assert registry.end_period(USER, T0 + 60, ENDED_DEREGISTERED) is None

    enroll(registry)
    first, second = registry.periods(USER)
    assert (first.valid_to, second.valid_from) == (T0 + 50, T0 + 100)
    assert second.is_open


def test_a_period_cannot_end_before_it_began(registry: LinkRegistry):
    enroll(registry)

    ended = registry.end_period(USER, T0 - 500, ENDED_DEREGISTERED)

    assert ended is not None and ended.valid_to == T0


def test_switching_sharing_off_and_on_ends_and_resumes_the_period(registry: LinkRegistry):
    enroll(registry)

    assert registry.apply_permission(USER, granted=False, at=T0 + 100) == "ended"
    assert registry.apply_permission(USER, granted=True, at=T0 + 200) == "resumed"

    first, second = registry.periods(USER)
    assert (first.valid_to, first.ended_reason) == (T0 + 100, ENDED_PERMISSION)
    assert (second.valid_from, second.is_open, second.participant_id) == (T0 + 200, True, "p1")


def test_a_late_notification_does_not_undo_a_newer_one(registry: LinkRegistry):
    enroll(registry)

    registry.apply_permission(USER, granted=False, at=T0 + 100)
    registry.apply_permission(USER, granted=True, at=T0 + 200)
    stale = registry.apply_permission(USER, granted=False, at=T0 + 150)  # sent before the grant, delivered after it

    assert stale == "ignored"
    assert registry.periods(USER)[-1].is_open


def test_switching_sharing_on_does_not_resume_a_deregistered_user(registry: LinkRegistry):
    enroll(registry)
    registry.end_period(USER, T0 + 10, ENDED_DEREGISTERED)

    assert registry.apply_permission(USER, granted=True, at=T0 + 20) == "ignored"
    assert not any(period.is_open for period in registry.periods(USER))


def test_permission_notifications_for_an_unknown_user_write_nothing(registry: LinkRegistry, wearable_table):
    assert registry.apply_permission("stranger", granted=False, at=T0) == "ignored"
    assert wearable_table.scan()["Items"] == []


def test_sharing_switched_on_after_a_deregistration_or_withdrawal_never_resumes_the_study(registry: LinkRegistry):
    enroll(registry)
    registry.apply_permission(USER, granted=False, at=T0 + 100)  # sharing off: no period is open any more

    registry.end_period(USER, T0 + 150, ENDED_DEREGISTERED)  # then the user disconnects: nothing to close, but final
    assert registry.apply_permission(USER, granted=True, at=T0 + 200) == "ignored"

    assert not any(period.is_open for period in registry.periods(USER))


def test_a_new_enrolment_after_a_deregistration_can_be_switched_off_and_on_again(registry: LinkRegistry, clock: Clock):
    enroll(registry)
    registry.end_period(USER, T0 + 10, ENDED_DEREGISTERED)
    clock.now = T0 + 20
    enroll(registry)

    assert registry.apply_permission(USER, granted=False, at=T0 + 30) == "ended"
    assert registry.apply_permission(USER, granted=True, at=T0 + 40) == "resumed"


def test_a_purged_user_has_no_authorization_at_all_not_even_for_a_closed_period(registry: LinkRegistry):
    enroll(registry)
    registry.end_period(USER, T0 + 100, ENDED_DEREGISTERED)

    assert registry.purge(USER) is True

    assert registry.periods(USER) == ()
    assert registry.all_periods() == []
    assert [period.source_user_id for period in registry.all_periods(include_purged=True)] == [USER]
    assert registry.purge(USER) is False  # nothing left to purge
    assert registry.purge("stranger") is False


def test_unused_codes_of_a_participant_can_be_revoked_and_nobody_elses(registry: LinkRegistry):
    mine, other = registry.issue_code("p1", "dep-1", 3600), registry.issue_code("p2", "dep-1", 3600)
    used = registry.issue_code("p1", "dep-1", 3600)
    registry.enroll(USER, hash_code(used))

    assert registry.revoke_codes("p1") == 1

    assert registry.check_code(hash_code(mine)) is None
    assert registry.check_code(hash_code(other)) is not None


def test_a_code_used_after_the_scan_is_not_revoked_and_its_period_stays(registry: LinkRegistry):
    code = registry.issue_code("p1", "dep-1", 3600)
    original = registry._table.scan

    def scan_then_use(**kwargs):
        page = original(**kwargs)
        registry.enroll(USER, hash_code(code))  # the participant authorizes between the scan and the delete
        return page

    registry._table.scan = scan_then_use

    assert registry.revoke_codes("p1") == 0
    assert registry.open_period(USER) is not None
    assert registry._table.get_item(Key={"pk": f"code#{hash_code(code)}", "sk": "code"}, ConsistentRead=True)["Item"]["consumed_by"] == USER


def test_a_state_works_once_and_expires(registry: LinkRegistry, clock: Clock):
    registry.save_state("s1", "verifier", "hash", "binding")
    registry.save_state("s2", "verifier", "hash", "binding")

    assert registry.take_state("s1") == FlowState("verifier", "hash", "binding")
    assert registry.take_state("s1") is None
    clock.now += 16 * 60
    assert registry.take_state("s2") is None


def test_all_periods_lists_every_user(registry: LinkRegistry):
    enroll(registry, USER, "p1")
    enroll(registry, OTHER_USER, "p2")

    assert {(period.source_user_id, period.participant_id) for period in registry.all_periods()} == {
        (USER, "p1"),
        (OTHER_USER, "p2"),
    }
