from __future__ import annotations

import json

import boto3
import psycopg
import pytest

from telehealth_cloud import wearable_loader
from telehealth_cloud.garmin_oauth import TOKEN_URL, Client, GarminApi, Tokens, TokenVault
from telehealth_cloud.garmin_record import raw_key, user_prefix
from telehealth_cloud.garmin_registry import ENDED_WITHDRAWN, CodeRejected, LinkRegistry, hash_code

from .garmin_support import OTHER_USER, T0, USER, Clock, body_comp, daily, epoch, hrv, user_metrics

BUCKET = "raw-bucket"
STAMP = "20270115T080000000000Z"


class Setup:
    def __init__(self, table, conn: psycopg.Connection) -> None:
        self.clock = Clock(T0)
        self.conn = conn
        self.registry = LinkRegistry(table, clock=self.clock)
        self.s3 = boto3.client("s3")
        self.s3.create_bucket(Bucket=BUCKET, CreateBucketConfiguration={"LocationConstraint": "ap-southeast-2"})
        self.vault = TokenVault(boto3.client("secretsmanager"), "garmin/token")
        self.garmin_calls: list[tuple[str, str]] = []
        self.api = GarminApi(Client("id", "secret"), send=self.garmin, clock=self.clock)
        self.serial = 0

    def garmin(self, method: str, url: str, headers: dict, body: bytes | None) -> tuple[int, bytes]:
        self.garmin_calls.append((method, url))
        if url == TOKEN_URL:
            answer = {"access_token": "new-access", "refresh_token": "new-refresh", "expires_in": 86400, "refresh_token_expires_in": 7775998}
            return 200, json.dumps(answer).encode()
        return 204, b""

    def enroll(self, user: str = USER, participant: str = "p1") -> None:
        self.registry.enroll(user, hash_code(self.registry.issue_code(participant, "dep-1", 3600)))

    def put(self, summary_type: str, records: list[dict], stamp: str = STAMP, user: str = USER) -> str:
        self.serial += 1
        key = raw_key(user, summary_type, stamp, f"{self.serial:032x}")
        self.s3.put_object(Bucket=BUCKET, Key=key, Body=json.dumps({summary_type: records}).encode())
        return key

    def load(self, **kwargs) -> wearable_loader.LoadReport:
        return wearable_loader.load(self.conn, self.s3, BUCKET, self.registry, **kwargs)

    def scalar(self, sql: str):
        return self.conn.execute(sql).fetchone()[0]


@pytest.fixture
def setup(wearable_table, wearable_db) -> Setup:
    return Setup(wearable_table, wearable_db)


def test_raw_objects_become_samples_and_are_not_read_again(setup: Setup):
    setup.enroll()
    setup.put("dailies", [daily(start=T0 + 10, hr={15: 70, 30: 72})])

    first = setup.load()
    reads = []
    original = setup.s3.get_object
    setup.s3.get_object = lambda **kwargs: reads.append(kwargs) or original(**kwargs)
    second = setup.load()

    assert (first.objects, first.loaded, first.outcomes["inserted"], first.ok) == (1, 1, 1, True)
    assert (second.objects, reads) == (0, [])
    assert setup.scalar("SELECT count(*) FROM wearable_sample WHERE metric_id = 'hr_bpm'") == 2
    assert setup.scalar("SELECT count(*) FROM wearable_link") == 1


def test_the_other_health_summaries_are_stored_whole_and_only_those_inside_the_period_are_loaded(setup: Setup):
    setup.enroll()  # opens at T0, 2027-01-15 08:00 UTC
    setup.put("userMetrics", [user_metrics(date="2027-01-15"), user_metrics(date="2027-01-10")])
    setup.put("bodyComps", [body_comp(at=T0 + 60), body_comp(at=T0 - 7200)])
    setup.put("hrv", [hrv(start=T0 + 100, values={300: 32, 600: 24})])

    report = setup.load()

    assert (report.unauthorized, report.outcomes["inserted"], report.ok) == (2, 3, True)
    assert setup.conn.execute("SELECT summary_type, count(*) FROM wearable_summary GROUP BY 1 ORDER BY 1").fetchall() == [("bodyComps", 1), ("hrv", 1), ("userMetrics", 1)]
    assert setup.scalar("SELECT count(*) FROM wearable_sample WHERE metric_id = 'hrv_rmssd_ms'") == 2


def test_a_late_shorter_resend_stored_after_the_longer_version_changes_nothing(setup: Setup):
    setup.enroll()
    setup.put("dailies", [daily(start=T0 + 10, duration=7200, hr={15: 70, 30: 73})], stamp="20270115T080000000000Z")
    setup.put("dailies", [daily(start=T0 + 10, duration=3600, hr={15: 70, 30: 72, 45: 74})], stamp="20270115T090000000000Z")

    report = setup.load()

    assert (report.outcomes["inserted"], report.outcomes["stale"]) == (1, 1)
    assert setup.scalar("SELECT count(*) FROM wearable_sample WHERE metric_id = 'hr_bpm'") == 2


def test_a_record_measured_after_its_period_ended_is_not_loaded(setup: Setup):
    setup.enroll()
    setup.registry.end_period(USER, T0 + 1000, ENDED_WITHDRAWN)
    setup.put("dailies", [daily(start=T0 + 2000, duration=600), daily(start=T0 + 500, duration=300)])

    report = setup.load()

    assert (report.unauthorized, report.outcomes["inserted"], report.ok) == (1, 1, True)
    assert setup.scalar("SELECT min(start_time) = max(start_time) FROM wearable_summary")


def test_a_record_the_loader_cannot_use_is_reported_and_its_object_is_tried_again(setup: Setup):
    setup.enroll()
    broken = daily(start=T0 + 10) | {"timeOffsetHeartRateSamples": {"soon": 70}}
    setup.put("dailies", [broken, epoch(start=T0 + 10) | {"userId": USER}][:1])

    first, second = setup.load(), setup.load()

    assert (first.rejected, first.loaded, first.ok) == (1, 0, False)
    assert (second.objects, second.rejected) == (1, 1)
    assert setup.scalar("SELECT count(*) FROM wearable_summary") == 0


def test_a_record_the_database_refuses_is_set_aside_and_does_not_stop_the_run(setup: Setup):
    setup.enroll(USER)
    setup.enroll(OTHER_USER, "p2")
    # PostgreSQL's jsonb cannot hold \u0000, which the decoder has no reason to refuse.
    bad = daily(start=T0 + 20) | {"deviceName": "a\u0000b"}
    setup.put("dailies", [daily(start=T0 + 10), bad], user=USER)
    setup.put("dailies", [daily(OTHER_USER, T0 + 10)], user=OTHER_USER)

    first, second = setup.load(), setup.load()

    assert (first.rejected, first.loaded, first.ok) == (1, 1, False)
    assert (second.objects, second.rejected) == (1, 1)  # only the refused object is tried again
    assert setup.conn.execute("SELECT source_user_id, count(*) FROM wearable_summary GROUP BY 1 ORDER BY 1").fetchall() == sorted(
        [(USER, 1), (OTHER_USER, 1)]
    )


def test_an_object_holding_another_users_record_is_refused(setup: Setup):
    setup.enroll(USER)
    setup.enroll(OTHER_USER, "p2")
    setup.put("dailies", [daily(OTHER_USER, T0 + 10)], user=USER)

    report = setup.load()

    assert (report.rejected, report.ok) == (1, False)
    assert setup.scalar("SELECT count(*) FROM wearable_summary") == 0


def test_a_second_loader_run_at_the_same_time_is_refused(setup: Setup, database_url: str):
    with psycopg.connect(database_url, autocommit=True) as other:
        other.execute("SELECT pg_advisory_lock(%s)", (wearable_loader._LOADER_LOCK,))
        with pytest.raises(wearable_loader.LoaderBusy):
            setup.load()


def test_reloading_applies_a_corrected_period_to_objects_already_read(setup: Setup):
    setup.put("dailies", [daily(start=T0 + 10)])
    assert setup.load().unauthorized == 1  # nobody was authorized when it was read
    setup.enroll()

    assert setup.load().objects == 0
    reloaded = setup.load(reload=True)

    assert reloaded.outcomes["inserted"] == 1


def test_tokens_close_to_expiry_are_renewed_and_the_rest_left_alone(setup: Setup):
    now = T0
    setup.vault.save(USER, Tokens("old-access", "old-refresh", now + 100, now + 10 * 86400))
    setup.vault.save(OTHER_USER, Tokens("a", "keep", now + 100, now + 80 * 86400))

    refreshed, failed = wearable_loader.refresh_tokens(setup.vault, setup.api, now)

    assert (refreshed, failed) == (1, 0)
    assert setup.vault.load(USER).refresh_token == "new-refresh"
    assert setup.vault.load(OTHER_USER).refresh_token == "keep"


def test_a_token_garmin_refuses_to_renew_is_counted_as_failed(setup: Setup):
    setup.vault.save(USER, Tokens("a", "dead", T0 + 100, T0 + 86400))
    setup.api = GarminApi(Client("id", "secret"), send=lambda *args: (400, b'{"error":"invalid_grant"}'))

    assert wearable_loader.refresh_tokens(setup.vault, setup.api, T0) == (0, 1)
    assert setup.vault.load(USER).refresh_token == "dead"


def withdraw(setup: Setup, *, delete_data: bool, participant: str = "p1", s3=None, sleeps: list | None = None) -> wearable_loader.WithdrawReport:
    return wearable_loader.withdraw(
        participant,
        registry=setup.registry,
        vault=setup.vault,
        api=setup.api,
        s3=s3 or setup.s3,
        bucket=BUCKET,
        conn=setup.conn,
        delete_data=delete_data,
        now=T0 + 500,
        sleep=(sleeps if sleeps is not None else []).append,
    )


def test_withdrawing_stops_collection_and_unregisters_but_keeps_the_data_unless_told_to_delete(setup: Setup):
    setup.enroll()
    setup.vault.save(USER, Tokens("a", "r", T0 + 86400 * 2, T0 + 80 * 86400))
    setup.put("dailies", [daily(start=T0 + 10)])
    setup.load()

    report = withdraw(setup, delete_data=False)

    assert (report.users, report.unregistered, report.failed) == ([USER], 1, 0)
    assert ("DELETE", "https://apis.garmin.com/partner-gateway/rest/user/registration") in setup.garmin_calls
    assert setup.vault.load(USER) is None
    (period,) = setup.registry.periods(USER)
    assert (period.valid_to, period.ended_reason) == (T0 + 500, ENDED_WITHDRAWN)
    assert setup.scalar("SELECT count(*) FROM wearable_summary") == 1
    assert setup.s3.list_objects_v2(Bucket=BUCKET)["KeyCount"] == 1


def test_withdrawing_with_deletion_removes_only_that_participants_objects_and_rows(setup: Setup):
    setup.enroll(USER, "p1")
    setup.enroll(OTHER_USER, "p2")
    setup.put("dailies", [daily(USER, T0 + 10)], user=USER)
    setup.put("dailies", [daily(OTHER_USER, T0 + 10)], user=OTHER_USER)
    setup.load()

    report = withdraw(setup, delete_data=True)

    assert (report.objects_deleted, report.rows_deleted > 0) == (1, True)
    assert [obj["Key"].split("/")[2] for obj in setup.s3.list_objects_v2(Bucket=BUCKET)["Contents"]] == [f"user={OTHER_USER}"]
    assert setup.conn.execute("SELECT DISTINCT source_user_id FROM wearable_summary").fetchall() == [(OTHER_USER,)]
    assert user_prefix(USER) not in {row[0][: len(user_prefix(USER))] for row in setup.conn.execute("SELECT object_key FROM wearable_loaded_object")}


def test_a_purged_participants_late_push_is_not_loaded_even_inside_the_closed_period(setup: Setup):
    setup.enroll()
    setup.vault.save(USER, Tokens("a", "r", T0 + 86400 * 2, T0 + 80 * 86400))
    sleeps: list[float] = []
    withdraw(setup, delete_data=True, sleeps=sleeps)
    assert sleeps == [wearable_loader.SETTLE_S]  # longer than the receiver's cache (at most 90 s) plus its 25 s timeout

    setup.put("dailies", [daily(start=T0 + 100, duration=200)])  # measured before the withdrawal, delivered after it
    report = setup.load()

    assert (report.unauthorized, report.outcomes["inserted"]) == (1, 0)
    assert setup.scalar("SELECT count(*) FROM wearable_summary") == 0
    assert setup.scalar("SELECT count(*) FROM wearable_link") == 0  # the mapping is not copied back into the database


def test_withdrawing_again_after_a_purge_still_finds_the_account_and_sweeps_late_objects(setup: Setup):
    setup.enroll()
    withdraw(setup, delete_data=True)
    setup.put("dailies", [daily(start=T0 + 100, duration=200)])  # a warm receiver stored it just after the purge

    report = withdraw(setup, delete_data=True)

    assert (report.users, report.objects_deleted) == ([USER], 1)
    assert setup.s3.list_objects_v2(Bucket=BUCKET)["KeyCount"] == 0


def test_an_account_shared_with_another_participant_keeps_its_data_and_the_other_participants_period(setup: Setup):
    setup.enroll(USER, "p1")
    setup.registry.end_period(USER, T0 + 100, ENDED_WITHDRAWN)  # the Garmin account passed to p2
    setup.clock.now = T0 + 200
    setup.enroll(USER, "p2")
    setup.put("dailies", [daily(start=T0 + 300, duration=60)])
    setup.load()

    report = withdraw(setup, delete_data=True)  # p1 leaves

    assert report.shared == [USER] and report.unregistered == 0 and report.objects_deleted == 0
    assert ("DELETE", "https://apis.garmin.com/partner-gateway/rest/user/registration") not in setup.garmin_calls
    assert setup.registry.periods(USER)[-1].is_open  # p2's period is untouched
    assert setup.scalar("SELECT count(*) FROM wearable_summary") == 1


def test_objects_s3_failed_to_delete_make_the_withdrawal_fail_instead_of_reporting_success(setup: Setup):
    setup.enroll()
    setup.put("dailies", [daily(start=T0 + 10)])

    class Refusing:
        def __getattr__(self, name):
            return getattr(setup.s3, name)

        def delete_objects(self, **kwargs):
            return {"Errors": [{"Key": kwargs["Delete"]["Objects"][0]["Key"], "Code": "AccessDenied"}]}

    with pytest.raises(wearable_loader.WithdrawFailed):
        withdraw(setup, delete_data=True, s3=Refusing())

    assert setup.s3.list_objects_v2(Bucket=BUCKET)["KeyCount"] == 1


def test_a_participant_cannot_authorize_again_while_the_withdrawal_is_talking_to_garmin(setup: Setup):
    setup.enroll()
    spare = setup.registry.issue_code("p1", "dep-1", 3600)
    setup.vault.save(USER, Tokens("a", "r", T0 + 86400 * 2, T0 + 80 * 86400))
    attempts: list[str] = []
    answer = setup.garmin

    def garmin_while_participant_retries(method: str, url: str, headers: dict, body: bytes | None) -> tuple[int, bytes]:
        try:
            setup.registry.enroll(OTHER_USER, hash_code(spare))
            attempts.append("enrolled")
        except CodeRejected:
            attempts.append("rejected")
        return answer(method, url, headers, body)

    setup.api = GarminApi(Client("id", "secret"), send=garmin_while_participant_retries, clock=setup.clock)

    withdraw(setup, delete_data=False)

    assert attempts == ["rejected"]
    assert setup.registry.open_period(OTHER_USER) is None


def test_withdrawing_revokes_the_participants_unused_enrolment_codes(setup: Setup):
    setup.enroll()
    spare = setup.registry.issue_code("p1", "dep-1", 3600)

    report = withdraw(setup, delete_data=False)

    assert report.codes_revoked == 1 and setup.registry.check_code(hash_code(spare)) is None


def test_a_renewed_token_is_kept_when_the_unregistration_that_follows_fails(setup: Setup):
    setup.enroll()
    setup.vault.save(USER, Tokens("expired", "old-refresh", T0 - 10, T0 + 80 * 86400))
    original = setup.garmin

    def delete_fails(method, url, headers, body):
        return (500, b"") if method == "DELETE" else original(method, url, headers, body)

    setup.api = GarminApi(Client("id", "secret"), send=delete_fails, clock=setup.clock)
    report = withdraw(setup, delete_data=False)

    assert (report.unregistered, report.failed) == (0, 1)
    assert setup.vault.load(USER).refresh_token == "new-refresh"  # Garmin replaced the old one: a retry needs this


def test_a_refused_refresh_says_nothing_about_the_registration(setup: Setup):
    setup.enroll()
    setup.vault.save(USER, Tokens("expired", "dead", T0 - 10, T0 + 80 * 86400))
    setup.api = GarminApi(Client("id", "secret"), send=lambda *args: (401, b""), clock=setup.clock)

    report = withdraw(setup, delete_data=False)

    assert (report.unregistered, report.failed) == (0, 1)
    assert setup.vault.load(USER) is not None


def test_a_token_garmin_no_longer_knows_is_dropped_and_other_errors_leave_it_for_a_retry(setup: Setup):
    setup.enroll()
    setup.vault.save(USER, Tokens("a", "r", T0 + 86400 * 2, T0 + 80 * 86400))
    setup.api = GarminApi(Client("id", "secret"), send=lambda *args: (401, b""))
    assert withdraw(setup, delete_data=False).unregistered == 1
    assert setup.vault.load(USER) is None

    setup.enroll(OTHER_USER, "p2")
    setup.vault.save(OTHER_USER, Tokens("a", "r", T0 + 86400 * 2, T0 + 80 * 86400))
    setup.api = GarminApi(Client("id", "secret"), send=lambda *args: (500, b""))
    report = withdraw(setup, delete_data=False, participant="p2")

    assert (report.unregistered, report.failed) == (0, 1)
    assert setup.vault.load(OTHER_USER) is not None
