from __future__ import annotations

import base64
import json
import logging

import boto3
import pytest
from botocore.exceptions import ClientError

from telehealth_cloud.garmin_oauth import Tokens, TokenVault
from telehealth_cloud.garmin_receiver import MAX_BODY_BYTES, Receiver
from telehealth_cloud.garmin_record import digest
from telehealth_cloud.garmin_registry import ENDED_DEREGISTERED, LinkRegistry, hash_code

from .garmin_support import OTHER_USER, T0, USER, Clock, activity, activity_details, daily, epoch

BUCKET = "raw-bucket"
TOKEN = "path-token"
GARMIN_IP = "204.77.162.10"


class Harness:
    def __init__(self, table, clock: Clock) -> None:
        self.clock = clock
        self.registry = LinkRegistry(table, clock=clock)
        self.s3 = boto3.client("s3")
        self.s3.create_bucket(Bucket=BUCKET, CreateBucketConfiguration={"LocationConstraint": "ap-southeast-2"})
        self.vault = TokenVault(boto3.client("secretsmanager"), "garmin/token")
        self.monotonic = Clock(0.0)
        self.receiver = self.build(self.registry)

    def build(self, registry, s3=None) -> Receiver:
        return Receiver(
            registry=registry,
            vault=self.vault,
            s3=s3 or self.s3,
            bucket=BUCKET,
            networks=["204.77.162.0/23", "98.199.124.0/23"],
            push_token=lambda: TOKEN,
            cache_ttl_s=60.0,
            clock=self.clock,
            monotonic=self.monotonic,
            new_id=iter(f"{n:032x}" for n in range(1000)).__next__,
        )

    def enroll(self, user: str = USER, participant: str = "p1") -> None:
        self.registry.enroll(user, hash_code(self.registry.issue_code(participant, "dep-1", 3600)))

    def push(self, body, *, ip: str = GARMIN_IP, token: str = TOKEN, raw: bytes | None = None) -> dict:
        data = raw if raw is not None else json.dumps(body).encode()
        event = {
            "requestContext": {"http": {"sourceIp": ip}},
            "pathParameters": {"token": token},
            "body": base64.b64encode(data).decode(),
            "isBase64Encoded": True,
        }
        return self.receiver.handle(event)

    def objects(self) -> dict[str, dict]:
        listing = self.s3.list_objects_v2(Bucket=BUCKET).get("Contents", [])
        return {entry["Key"]: json.loads(self.s3.get_object(Bucket=BUCKET, Key=entry["Key"])["Body"].read()) for entry in listing}


@pytest.fixture
def harness(wearable_table) -> Harness:
    return Harness(wearable_table, Clock(T0))


def test_authorized_records_are_stored_per_user_and_type_with_their_counts(harness: Harness):
    harness.enroll()
    record = daily(start=T0 + 10)

    response = harness.push({"dailies": [record]})

    assert response["statusCode"] == 200
    ((key, stored),) = harness.objects().items()
    assert key.startswith(f"raw/garmin/user={USER}/dailies/") and key.endswith("-" + f"{0:032x}.json")
    assert stored == {"dailies": [record]}
    metadata = harness.s3.head_object(Bucket=BUCKET, Key=key)["Metadata"]
    assert (metadata["kept"], metadata["dropped"]) == ("1", "0")
    assert len(metadata["body-sha256"]) == 64


def test_a_record_of_a_user_without_authorization_is_acknowledged_and_never_stored(harness: Harness):
    harness.enroll(USER)

    response = harness.push({"dailies": [daily(USER, T0 + 10), daily(OTHER_USER, T0 + 10)]})

    assert response["statusCode"] == 200
    assert [key.split("/")[2] for key in harness.objects()] == [f"user={USER}"]


def test_nothing_authorized_means_200_and_no_object(harness: Harness):
    response = harness.push({"dailies": [daily(OTHER_USER)]})

    assert response["statusCode"] == 200
    assert harness.objects() == {}


def test_only_records_measured_inside_a_period_are_kept(harness: Harness):
    harness.enroll()  # opens at T0
    before = daily(start=T0 - 3600, duration=3600)  # ends exactly when the period begins
    straddling = daily(start=T0 - 1800, duration=3600)

    harness.push({"dailies": [before, straddling]})

    ((_, stored),) = harness.objects().items()
    assert stored == {"dailies": [straddling]}


def test_a_spot_check_is_kept_or_dropped_by_the_time_of_its_readings_not_of_its_start(harness: Harness):
    harness.enroll()  # open from T0
    spot = {"userId": USER, "summaryId": "s", "startTimeInSeconds": T0 - 7200, "durationInSeconds": 0, "onDemand": True}
    consented = spot | {"timeOffsetSpo2Values": {"7300": 94}}  # measured at T0 + 100
    before_consent = spot | {"summaryId": "t", "timeOffsetSpo2Values": {"60": 95}}  # measured at T0 - 7140

    harness.push({"pulseox": [consented, before_consent]})

    ((_, stored),) = harness.objects().items()
    assert stored == {"pulseox": [consented]}


def test_a_period_that_covers_no_time_keeps_nothing(harness: Harness):
    harness.enroll()
    harness.registry.end_period(USER, T0, ENDED_DEREGISTERED)  # registered and unregistered in the same second

    harness.push({"dailies": [daily(start=T0 - 100, duration=200)]})

    assert harness.objects() == {}


def test_a_denial_from_a_stale_cache_is_checked_against_the_registry_before_data_is_dropped(harness: Harness):
    harness.enroll()
    harness.registry.apply_permission(USER, granted=False, at=T0 + 100)
    harness.push({"dailies": [daily(start=T0 + 10, duration=50)]})  # this instance now caches the closed period
    harness.registry.apply_permission(USER, granted=True, at=T0 + 200)  # another instance saw the notification

    harness.push({"dailies": [daily(start=T0 + 300, duration=60)]})

    assert len(harness.objects()) == 2  # an acknowledged record is never resent: it must not be dropped on a stale denial


def test_a_user_enrolled_just_after_a_denied_push_is_not_denied_from_a_cached_absence(harness: Harness):
    assert harness.push({"dailies": [daily(start=T0 + 10)]})["statusCode"] == 200
    assert harness.objects() == {}
    harness.enroll()

    harness.push({"dailies": [daily(start=T0 + 20)]})

    assert len(harness.objects()) == 1


def test_bodies_that_overflow_or_nest_too_deep_are_refused_with_an_alarm_not_a_crash(harness: Harness, caplog: pytest.LogCaptureFixture):
    harness.enroll()
    huge = b'{"dailies": [{"userId": "u1", "startTimeInSeconds": 1' + b"0" * 400 + b"}]}"
    nested = b"[" * 200_000 + b"]" * 200_000

    with caplog.at_level(logging.ERROR):
        statuses = [harness.push(None, raw=body)["statusCode"] for body in (huge, nested)]

    assert statuses == [400, 400]
    assert sum("ALARM" in record.message for record in caplog.records) == 2


def test_summary_types_the_project_does_not_collect_are_dropped(harness: Harness):
    harness.enroll()

    file = {"userId": USER, "summaryId": "f", "fileType": "FIT", "callbackURL": "https://apis.garmin.com/wellness-api/rest/activityFile?id=1", "startTimeInSeconds": T0 + 10}

    response = harness.push({"activityFiles": [file]})  # a callback URL that works once: not collected

    assert response["statusCode"] == 200
    assert harness.objects() == {}


def test_activity_summaries_are_kept_by_the_time_of_the_activity(harness: Harness):
    harness.enroll()  # opens at T0
    during, before = activity(start=T0 + 60, duration=600), activity(start=T0 - 7200, duration=600)

    harness.push({"activities": [during, before], "moveIQActivities": [{"userId": USER, "summaryId": "m", "calendarDate": "2027-01-15", "startTimeInSeconds": T0 + 5, "durationInSeconds": 300, "activityType": "Running"}]})

    stored = {summary_type: len(records) for body in harness.objects().values() for summary_type, records in body.items()}
    assert stored == {"activities": 1, "moveIQActivities": 1}


def test_activity_details_are_stored_by_the_time_of_their_summary(harness: Harness):
    harness.enroll()  # opens at T0
    during, before = activity_details(start=T0 + 60), activity_details(start=T0 - 7200)

    response = harness.push({"activityDetails": [during, before]})

    assert response["statusCode"] == 200
    stored = [record for body in harness.objects().values() for record in body["activityDetails"]]
    assert stored == [during]


def test_a_summary_with_only_a_date_is_kept_when_that_date_could_overlap_the_period_and_dropped_when_it_could_not(harness: Harness):
    harness.enroll()  # opens at T0, 2027-01-15 08:00 UTC
    during = {"userId": USER, "summaryId": "m1", "calendarDate": "2027-01-15", "vo2Max": 48.0}
    long_before = {"userId": USER, "summaryId": "m0", "calendarDate": "2027-01-10", "vo2Max": 47.0}

    harness.push({"userMetrics": [during, long_before]})

    ((_, stored),) = harness.objects().items()
    assert stored == {"userMetrics": [during]}


@pytest.mark.parametrize("kwargs", [{"ip": "8.8.8.8"}, {"token": "guess"}, {"ip": "not an address"}])
def test_a_caller_that_is_not_garmin_is_refused(harness: Harness, kwargs):
    harness.enroll()

    assert harness.push({"dailies": [daily(start=T0 + 10)]}, **kwargs)["statusCode"] == 403
    assert harness.objects() == {}


def test_a_body_that_cannot_be_attributed_is_refused_whole(harness: Harness, caplog: pytest.LogCaptureFixture):
    harness.enroll()
    good = daily(start=T0 + 10)
    no_user = {k: v for k, v in daily(start=T0 + 10).items() if k != "userId"}

    with caplog.at_level(logging.ERROR):
        refused = harness.push({"dailies": [good, no_user]})
        not_json = harness.push(None, raw=b"{not json")

    assert (refused["statusCode"], not_json["statusCode"]) == (400, 400)
    assert harness.objects() == {}
    assert sum("ALARM" in record.message for record in caplog.records) == 2
    assert "RecordError: userId is missing or malformed" in caplog.text
    assert "JSONDecodeError: Expecting property name" in caplog.text


def test_a_body_over_the_limit_is_refused_with_an_alarm(harness: Harness, caplog: pytest.LogCaptureFixture):
    with caplog.at_level(logging.ERROR):
        response = harness.push(None, raw=b" " * (MAX_BODY_BYTES + 1))

    assert response["statusCode"] == 413
    assert "ALARM" in caplog.text


def test_an_unreadable_registry_gives_503_unless_a_fresh_answer_is_cached(harness: Harness):
    harness.enroll()
    assert harness.push({"dailies": [daily(start=T0 + 10)]})["statusCode"] == 200

    class Down:
        def periods(self, user):
            raise ClientError({"Error": {"Code": "ProvisionedThroughputExceededException", "Message": "x"}}, "Query")

    harness.receiver._registry = Down()
    harness.monotonic.now = 59
    assert harness.push({"dailies": [daily(start=T0 + 20)]})["statusCode"] == 200  # answered from the cache
    harness.monotonic.now = 61
    objects_before = len(harness.objects())

    assert harness.push({"dailies": [daily(start=T0 + 30)]})["statusCode"] == 503
    assert len(harness.objects()) == objects_before


def test_a_failed_write_gives_503_and_logs_digests_not_content(harness: Harness, caplog: pytest.LogCaptureFixture):
    harness.enroll()
    record = daily(start=T0 + 10, steps=987654)

    class Failing:
        def put_object(self, **kwargs):
            raise ClientError({"Error": {"Code": "InternalError", "Message": "x"}}, "PutObject")

    receiver = harness.build(harness.registry, s3=Failing())
    with caplog.at_level(logging.ERROR):
        response = receiver.handle(
            {
                "requestContext": {"http": {"sourceIp": GARMIN_IP}},
                "pathParameters": {"token": TOKEN},
                "body": json.dumps({"dailies": [record]}),
            }
        )

    assert response["statusCode"] == 503
    assert digest(record) in caplog.text
    assert "987654" not in caplog.text


def test_a_deregistration_ends_the_period_and_removes_the_token(harness: Harness):
    harness.enroll()
    harness.vault.save(USER, Tokens("a", "r", T0 + 86400, T0 + 90 * 86400))
    harness.push({"dailies": [daily(start=T0 + 10)]})  # warms the cache with the open period
    harness.clock.now = T0 + 500

    assert harness.push({"deregistrations": [{"userId": USER}]})["statusCode"] == 200

    (period,) = harness.registry.periods(USER)
    assert (period.valid_to, period.ended_reason) == (T0 + 500, ENDED_DEREGISTERED)
    assert harness.vault.load(USER) is None
    before = len(harness.objects())
    harness.push({"dailies": [daily(start=T0 + 600)]})
    assert len(harness.objects()) == before


def test_switching_sharing_off_stops_data_measured_after_the_change(harness: Harness):
    harness.enroll()
    notification = {"userPermissionsChange": [{"userId": USER, "permissions": ["ACTIVITY_EXPORT"], "changeTimeInSeconds": T0 + 1000}]}

    assert harness.push(notification)["statusCode"] == 200
    harness.push({"dailies": [daily(start=T0 + 1200, duration=600)]})

    assert harness.objects() == {}
    harness.push({"epochs": [epoch(start=T0 + 400)]})
    assert len(harness.objects()) == 1  # measured while sharing was on
