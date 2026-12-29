"""Device API: heartbeat authorisation, presence, configuration convergence (cloud-design.md section 8)."""

from __future__ import annotations

import json
import random
import threading
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from fastapi.testclient import TestClient

from telehealth_cloud import deviceconfig, heartbeat
from telehealth_cloud.authz import Authorizer
from telehealth_cloud.batch import Rejection
from telehealth_cloud.cli import main
from telehealth_cloud.config import Settings
from telehealth_cloud.db import open_pool
from telehealth_cloud.device_app import create_device_app
from telehealth_cloud.fake_pi import HEARTBEAT_PATH, make_device_report, make_heartbeat, make_stream_report
from telehealth_cloud.identity import SERIAL_HEADER, SUBJECT_HEADER, ClientCertificate

from .conftest import CERT_SERIAL, REPORTER, identity_headers

NOW = datetime(2026, 12, 8, 6, 0, 0, tzinfo=UTC)


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def client(control_database_url, control, clock) -> Iterator[TestClient]:
    # The telemetry store is deliberately unreachable: the Device API must not need it.
    settings = Settings(database_url="postgresql://nobody@127.0.0.1:1/none", control_database_url=control_database_url)
    with TestClient(create_device_app(settings, clock=clock), headers=identity_headers()) as test_client:
        yield test_client


def beat(client: TestClient, clock: Clock, devices=None, **kwargs):
    """A heartbeat sent now, from rp-1 with its one assigned UNO unless `devices` says otherwise."""
    if devices is None:
        devices = [make_device_report("uno-1", "dep-1", [make_stream_report("s1", 0, 9, 10)])]
    return client.post(HEARTBEAT_PATH, content=make_heartbeat(kwargs.pop("sent_at", clock.now), devices, **kwargs))


def presence(control: psycopg.Connection) -> tuple:
    return control.execute(
        "SELECT last_seen_at, sent_at, applied_config_version, desired_config_version, pending_batches FROM device_presence"
    ).fetchone()


# -- who may call --------------------------------------------------------------------------------


def test_a_heartbeat_without_a_forwarded_certificate_is_401(client: TestClient, clock: Clock):
    reply = client.post(HEARTBEAT_PATH, content=make_heartbeat(clock.now, []), headers={SERIAL_HEADER: "", SUBJECT_HEADER: ""})
    assert (reply.status_code, reply.json()["reason"]) == (401, "client_certificate_required")


@pytest.mark.parametrize("status", ["pending", "disabled"])
def test_a_reporter_that_is_not_active_gets_no_answer_and_leaves_no_trace(client: TestClient, clock: Clock, control, status: str):
    control.execute("UPDATE reporter SET status = %s", (status,))
    reply = beat(client, clock)
    assert (reply.status_code, reply.json()["reason"]) == (403, "reporter_not_active")
    assert control.execute("SELECT count(*) FROM device_presence").fetchone()[0] == 0


def test_the_device_api_runs_without_the_telemetry_store(client: TestClient, clock: Clock):
    assert beat(client, clock).status_code == 200
    assert client.get("/healthz").json() == {"status": "ok"}


@pytest.mark.parametrize("body", [b"not json", b"[]", b'{"schema": "other"}', b"x" * (heartbeat.MAX_BODY_BYTES + 1)])
def test_a_body_that_is_not_a_heartbeat_is_refused_and_nothing_is_recorded(client: TestClient, control, body: bytes):
    reply = client.post(HEARTBEAT_PATH, content=body)
    assert reply.status_code in (413, 422)
    assert control.execute("SELECT count(*) FROM device_presence").fetchone()[0] == 0


# -- presence ------------------------------------------------------------------------------------


def test_the_first_heartbeat_is_recorded_and_answered_with_the_default_configuration(client: TestClient, clock: Clock, control):
    reply = beat(client, clock, pending_batches=2, oldest_pending_at=clock.now - timedelta(minutes=3))
    answer = reply.json()
    assert reply.status_code == 200 and answer["recorded"] is True
    assert answer["config"] == {
        "config_version": "edge-default-v1",
        "settings": {"batch_period_s": 60, "heartbeat_period_s": 60, "backfill_records_per_min": 600},
    }
    assert answer["report_phase_s"] == deviceconfig.report_phase_s(REPORTER)
    assert answer["backfill"] == [] and answer["ignored_devices"] == []
    assert answer["server_time"].startswith("2026-12-08T06:00:00")
    seen, sent, applied, desired, pending = presence(control)
    assert (seen, sent, applied, desired, pending) == (clock.now, clock.now, None, "edge-default-v1", 2)
    assert control.execute("SELECT stream_id, delivered_count FROM presence_stream").fetchall() == [("s1", 10)]


def test_last_seen_is_our_entry_time_not_the_time_the_pi_claims(client: TestClient, clock: Clock, control):
    assert beat(client, clock, sent_at=clock.now - timedelta(seconds=40)).json()["recorded"] is True
    assert presence(control)[:2] == (clock.now, clock.now - timedelta(seconds=40))


def test_an_older_snapshot_is_answered_but_never_replaces_a_newer_one(client: TestClient, clock: Clock, control):
    assert beat(client, clock, pending_batches=1).json()["recorded"] is True
    stale = beat(client, clock, sent_at=clock.now - timedelta(seconds=30), pending_batches=9)
    assert stale.status_code == 200 and stale.json()["recorded"] is False
    assert stale.json()["config"]["config_version"] == "edge-default-v1"
    assert presence(control)[4] == 1


def test_a_pi_without_a_trusted_clock_is_ordered_by_arrival(client: TestClient, clock: Clock, control):
    assert beat(client, clock, sent_at=datetime(2026, 1, 1, tzinfo=UTC), clock_synced=False, pending_batches=1).json()["recorded"]
    clock.advance(60)
    assert beat(client, clock, sent_at=datetime(2026, 1, 1, tzinfo=UTC), clock_synced=False, pending_batches=2).json()["recorded"]
    _, sent_at, _, _, pending = presence(control)
    assert (sent_at, pending) == (clock.now, 2)


def test_a_synchronised_clock_far_from_ours_is_not_believed(client: TestClient, clock: Clock, control):
    assert beat(client, clock, sent_at=clock.now + timedelta(days=30), clock_synced=True).json()["recorded"]
    clock.advance(60)
    assert beat(client, clock, clock_synced=True).json()["recorded"]  # a future sent_at would have blocked this one
    assert presence(control)[1] == clock.now


def test_concurrent_snapshots_leave_the_newest_whatever_the_order(control_database_url, control, clock: Clock):
    settings = Settings(control_database_url=control_database_url)
    pool = open_pool(control_database_url, settings)
    try:
        grant = Authorizer(pool, settings).grant_for(ClientCertificate(CERT_SERIAL, REPORTER), NOW)
        sent = [NOW + timedelta(seconds=n) for n in range(20)]
        random.Random(7).shuffle(sent)
        errors: list[BaseException] = []

        def send(moment: datetime) -> None:
            try:
                snapshot = heartbeat.parse_snapshot(make_heartbeat(moment, [], pending_batches=int((moment - NOW).total_seconds())))
                heartbeat.record(pool, grant, snapshot, NOW + timedelta(seconds=30))
            except BaseException as error:  # noqa: BLE001 - reported below
                errors.append(error)

        threads = [threading.Thread(target=send, args=(moment,)) for moment in sent]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert not errors
        _, sent_at, _, _, pending = presence(control)
        assert (sent_at, pending) == (NOW + timedelta(seconds=19), 19)
    finally:
        pool.close()


def test_devices_the_reporter_is_not_assigned_are_ignored_and_named(client: TestClient, clock: Clock, control):
    devices = [
        make_device_report("uno-1", "dep-1", [make_stream_report("s1", 0, 9, 10)]),
        make_device_report("uno-2", "dep-1", [make_stream_report("other", 0, 4, 5)]),  # assigned to nobody
        make_device_report("uno-018", "dep-1", [make_stream_report("wrong-deployment", 0, 4, 5)]),  # assigned for install-042
    ]
    answer = beat(client, clock, devices=devices).json()
    assert answer["ignored_devices"] == ["uno-018", "uno-2"]
    assert control.execute("SELECT device_id, stream_id FROM presence_stream").fetchall() == [("uno-1", "s1")]
    kept = control.execute("SELECT devices FROM device_presence").fetchone()[0]
    assert [d["device_id"] for d in kept] == ["uno-1"]


def test_a_device_whose_assignment_ended_is_no_longer_reported(client: TestClient, clock: Clock, control):
    control.execute("UPDATE assignment SET valid_to = %s WHERE device_id = 'uno-1'", (NOW - timedelta(days=1),))
    assert beat(client, clock).json()["ignored_devices"] == ["uno-1"]


def test_streams_a_newer_snapshot_no_longer_names_are_dropped_and_the_mismatch_mark_survives(client: TestClient, clock: Clock, control):
    two = [make_device_report("uno-1", "dep-1", [make_stream_report("s1", 0, 9, 10), make_stream_report("s2", 0, 3, 4)])]
    beat(client, clock, devices=two)
    control.execute("UPDATE presence_stream SET mismatch_since = %s WHERE stream_id = 's1'", (NOW,))
    clock.advance(60)
    beat(client, clock, devices=[make_device_report("uno-1", "dep-1", [make_stream_report("s1", 0, 11, 12)])])
    assert control.execute("SELECT stream_id, delivered_count, mismatch_since FROM presence_stream").fetchall() == [("s1", 12, NOW)]


# -- configuration -------------------------------------------------------------------------------


def add_config(control: psycopg.Connection, version: str, **changes: int) -> None:
    deviceconfig.create(control, version, {"batch_period_s": 60, "heartbeat_period_s": 60, "backfill_records_per_min": 600} | changes)


def test_a_pushed_version_is_delivered_and_the_pi_reporting_it_back_is_convergence(client: TestClient, clock: Clock, control):
    add_config(control, "edge-v2", batch_period_s=30)
    assert beat(client, clock).json()["config"]["config_version"] == "edge-default-v1"

    deviceconfig.assign(control, "default", "", "edge-v2")
    clock.advance(60)
    answer = beat(client, clock, applied_config_version="edge-default-v1").json()
    assert answer["config"] == {
        "config_version": "edge-v2",
        "settings": {"batch_period_s": 30, "heartbeat_period_s": 60, "backfill_records_per_min": 600},
    }
    assert presence(control)[2:4] == ("edge-default-v1", "edge-v2")  # told, not yet applied

    clock.advance(60)
    beat(client, clock, applied_config_version="edge-v2")
    assert presence(control)[2:4] == ("edge-v2", "edge-v2")


def test_the_most_specific_assignment_wins_and_rolling_back_is_assigning_the_old_version(client: TestClient, clock: Clock, control):
    for version in ("edge-v2", "edge-v3", "edge-v4"):
        add_config(control, version, batch_period_s=int(version[-1]) * 10)
    deviceconfig.assign(control, "default", "", "edge-v2")
    assert beat(client, clock).json()["config"]["config_version"] == "edge-v2"

    control.execute("UPDATE reporter SET group_tag = 'canary'")
    deviceconfig.assign(control, "group", "canary", "edge-v3")
    clock.advance(60)
    assert beat(client, clock).json()["config"]["config_version"] == "edge-v3"

    deviceconfig.assign(control, "reporter", REPORTER, "edge-v4")
    clock.advance(60)
    assert beat(client, clock).json()["config"]["config_version"] == "edge-v4"

    control.execute("DELETE FROM config_assignment WHERE scope = 'reporter'")
    clock.advance(60)
    assert beat(client, clock).json()["config"]["config_version"] == "edge-v3"


def test_a_group_that_is_not_the_reporters_does_not_get_its_version(client: TestClient, clock: Clock, control):
    add_config(control, "edge-v2")
    deviceconfig.assign(control, "group", "canary", "edge-v2")
    assert beat(client, clock).json()["config"]["config_version"] == "edge-default-v1"


def test_a_refusal_reported_by_the_pi_is_kept_for_the_operator(client: TestClient, clock: Clock, control):
    beat(client, clock, applied_config_version="edge-default-v1", config_error={"config_version": "edge-v2", "reason": "batch_period_s must be an integer"})
    assert control.execute("SELECT config_error FROM device_presence").fetchone()[0] == {
        "config_version": "edge-v2",
        "reason": "batch_period_s must be an integer",
    }


def test_a_version_is_immutable_and_its_settings_are_checked(control: psycopg.Connection):
    add_config(control, "edge-v2")
    with pytest.raises(psycopg.errors.UniqueViolation):
        add_config(control, "edge-v2", batch_period_s=10)
    for bad in ({"batch_period_s": 4}, {"heartbeat_period_s": 3601}, {"backfill_records_per_min": 0}, {"batch_period_s": True}, {"batch_period_s": 5.5}):
        with pytest.raises(ValueError):
            add_config(control, "edge-bad", **bad)
    with pytest.raises(ValueError, match="unknown"):
        deviceconfig.validate_settings({"batch_period_s": 60, "heartbeat_period_s": 60, "backfill_records_per_min": 1, "log_lines_per_min": 5})
    with pytest.raises(ValueError, match="missing"):
        deviceconfig.validate_settings({"batch_period_s": 60})
    with pytest.raises(ValueError, match="unknown configuration"):
        deviceconfig.assign(control, "default", "", "no-such-version")
    with pytest.raises(ValueError, match="1 to 128 characters"):
        add_config(control, "v" * (deviceconfig.MAX_TEXT + 1))
    with pytest.raises(ValueError, match="1 to 128 characters"):
        add_config(control, "")
    add_config(control, "v" * deviceconfig.MAX_TEXT)  # the longest a heartbeat can carry back


def test_the_phase_is_stable_per_reporter_and_spread_across_reporters():
    assert deviceconfig.report_phase_s("rp-1") == deviceconfig.report_phase_s("rp-1")
    phases = {deviceconfig.report_phase_s(f"rp-{n}") for n in range(200)}
    assert len(phases) > 150 and all(0 <= phase < deviceconfig.PHASE_SPAN_S for phase in phases)


def test_the_admin_command_line_rolls_a_version_out_to_a_group_and_shows_whether_it_converged(
    client: TestClient, clock: Clock, control_database_url: str, control, capsys
):
    def admin(*args: str) -> int:
        return main(["--control-database-url", control_database_url, "admin", *args])

    settings = ["--setting", "batch_period_s=30", "--setting", "heartbeat_period_s=30", "--setting", "backfill_records_per_min=100"]
    assert admin("add-config", "edge-v2", *settings) == 0
    assert admin("add-config", "edge-bad", "--setting", "batch_period_s=1") == 1  # out of range, and the rest is missing
    assert admin("add-config", "edge-nan", "--setting", "batch_period_s=soon") == 1
    assert admin("assign-config", "edge-v2", "--group", "canary") == 0
    assert admin("assign-config", "no-such-version", "--default") == 1
    assert admin("set-group", REPORTER, "canary") == 0

    beat(client, clock)
    capsys.readouterr()
    assert admin("status") == 0
    assert "desired edge-v2, applied -: not converged" in capsys.readouterr().out

    clock.advance(60)
    beat(client, clock, applied_config_version="edge-v2", config_error=None)
    assert admin("status", "--reporter", REPORTER) == 0
    assert "desired edge-v2, applied edge-v2: converged" in capsys.readouterr().out
    assert admin("status", "--reporter", "nobody") == 1


# -- backfill requests ---------------------------------------------------------------------------


def open_request(control: psycopg.Connection, stream: str = "s1", deployment: str = "dep-1") -> int:
    return control.execute(
        "INSERT INTO backfill_request (reporter_id, device_id, deployment_id, stream_id, from_seq, to_seq, edge_count,"
        " cloud_count, created_at) VALUES (%s, 'uno-1', %s, %s, 0, 9, 10, 4, %s) RETURNING request_id",
        (REPORTER, deployment, stream, NOW),
    ).fetchone()[0]


def test_an_open_request_is_handed_over_until_it_is_closed(client: TestClient, clock: Clock, control):
    request_id = open_request(control)
    for _ in range(2):
        answer = beat(client, clock).json()
        assert answer["backfill"] == [
            {"request_id": request_id, "device_id": "uno-1", "deployment_id": "dep-1", "stream_id": "s1", "from_seq": 0, "to_seq": 9}
        ]
        clock.advance(60)
    assert control.execute("SELECT delivered_at FROM backfill_request").fetchone()[0] == NOW  # the first answer, not the last

    control.execute("UPDATE backfill_request SET state = 'closed', outcome = 'matched', closed_at = %s", (NOW,))
    assert beat(client, clock).json()["backfill"] == []


def test_another_reporters_request_is_not_handed_over(client: TestClient, clock: Clock, control):
    control.execute("INSERT INTO reporter (reporter_id, tenant_id, status) VALUES ('rp-2', 't1', 'active')")
    control.execute(
        "INSERT INTO backfill_request (reporter_id, device_id, deployment_id, stream_id, from_seq, to_seq, edge_count,"
        " cloud_count, created_at) VALUES ('rp-2', 'uno-2', 'dep-1', 'x', 0, 1, 2, 0, %s)",
        (NOW,),
    )
    assert beat(client, clock).json()["backfill"] == []


def test_a_request_is_handed_over_only_while_its_device_is_assigned_in_its_deployment_by_the_c4_period(
    control_database_url: str, clock: Clock, control
):
    # An answer cached for a minute would still show the old assignment; a cache that expires at once shows each change.
    settings = Settings(
        database_url="postgresql://nobody@127.0.0.1:1/none", control_database_url=control_database_url, auth_cache_ttl_s=1e-9
    )
    with TestClient(create_device_app(settings, clock=clock), headers=identity_headers()) as client:
        open_request(control, "s2", deployment="dep-2")  # uno-1 is assigned in dep-1 only
        request_id = open_request(control)
        assert [r["request_id"] for r in beat(client, clock).json()["backfill"]] == [request_id]

        # An end that is scheduled is still ahead: the assignment holds until then, and not after.
        control.execute("UPDATE assignment SET valid_to = %s WHERE device_id = 'uno-1'", (clock.now + timedelta(hours=1),))
        assert [r["request_id"] for r in beat(client, clock).json()["backfill"]] == [request_id]
        clock.advance(3600)
        assert beat(client, clock).json()["backfill"] == []


def test_requests_that_cannot_be_served_do_not_use_up_the_places_in_the_answer(client: TestClient, clock: Clock, control):
    for number in range(heartbeat.MAX_REQUESTS_PER_ANSWER):
        open_request(control, f"old-{number}", deployment="dep-2")  # older, and not assigned
    wanted = open_request(control)
    assert [r["request_id"] for r in beat(client, clock).json()["backfill"]] == [wanted]


def test_the_status_command_writes_what_a_pi_reported_without_its_control_characters(
    client: TestClient, clock: Clock, control_database_url: str, control, capsys
):
    beat(client, clock)
    control.execute(
        "UPDATE device_presence SET edge_version = %s, applied_config_version = %s, config_error = %s::jsonb",
        ("0.1\x1b[2J\x1b[31mred", "v\r1", json.dumps({"config_version": "v\n2", "reason": "bad\x07 \u202e"})),
    )
    control.execute(
        "INSERT INTO backfill_request (reporter_id, device_id, deployment_id, stream_id, from_seq, to_seq, edge_count,"
        " cloud_count, created_at) VALUES (%s, 'uno-1', 'dep-1', %s, 0, 9, 10, 4, %s)",
        (REPORTER, "s\x1b]0;title\x07", NOW),
    )
    capsys.readouterr()
    assert main(["--control-database-url", control_database_url, "admin", "status"]) == 0
    out = capsys.readouterr().out
    assert not any(ch in out for ch in "\x1b\r\x07\u202e")
    assert "0.1\\x1b[2J\\x1b[31mred" in out and "applied v\\r1" in out
    assert "refused v\\n2: bad\\x07 \\u202e" in out and "s\\x1b]0;title\\x07" in out
    assert len([line for line in out.splitlines() if line.startswith("backfill")]) == 1  # the request stays on one line


def test_the_pis_progress_is_recorded_and_never_goes_backwards(client: TestClient, clock: Clock, control):
    request_id = open_request(control)

    def state() -> tuple:
        return control.execute("SELECT edge_state, edge_resent, edge_done_at FROM backfill_request").fetchone()

    beat(client, clock, backfill=[{"request_id": request_id, "state": "queued", "resent": 3}])
    assert state() == ("queued", 3, None)
    clock.advance(60)
    beat(client, clock, backfill=[{"request_id": request_id, "state": "done", "resent": 10}])
    assert state() == ("done", 10, clock.now)
    clock.advance(60)
    beat(client, clock, backfill=[{"request_id": request_id, "state": "queued", "resent": 3}])  # a delayed, older report
    assert state() == ("done", 10, clock.now - timedelta(seconds=60))


def test_a_reporter_cannot_report_progress_on_a_request_that_is_not_its_own(client: TestClient, clock: Clock, control):
    control.execute("INSERT INTO reporter (reporter_id, tenant_id, status) VALUES ('rp-2', 't1', 'active')")
    foreign = control.execute(
        "INSERT INTO backfill_request (reporter_id, device_id, deployment_id, stream_id, from_seq, to_seq, edge_count,"
        " cloud_count, created_at) VALUES ('rp-2', 'uno-2', 'dep-1', 'x', 0, 1, 2, 0, %s) RETURNING request_id",
        (NOW,),
    ).fetchone()[0]
    beat(client, clock, backfill=[{"request_id": foreign, "state": "done", "resent": 2}])
    assert control.execute("SELECT edge_state FROM backfill_request").fetchone() == (None,)


# -- parsing -------------------------------------------------------------------------------------


def parse(**changes) -> heartbeat.Snapshot:
    document = json.loads(make_heartbeat(NOW, [make_device_report("uno-1", "dep-1", [make_stream_report("s1", 0, 9, 10)])]))
    document.update(changes)
    return heartbeat.parse_snapshot(json.dumps(document).encode())


def test_a_well_formed_snapshot_parses_to_what_it_says():
    snapshot = parse(pending_batches=3, oldest_pending_at="2026-12-08T05:50:00Z")
    assert snapshot.pending_batches == 3 and snapshot.oldest_pending_at == NOW - timedelta(minutes=10)
    stream = snapshot.devices[0].streams[0]
    assert (stream.stream_id, stream.first_seq, stream.last_seq, stream.delivered_count, stream.untimed_count) == ("s1", 0, 9, 10, 0)


@pytest.mark.parametrize(
    "changes",
    [
        {"schema": "envhealth.heartbeat.v2"},
        {"sent_at": None},
        {"sent_at": "2026-12-08T06:00:00+08:00"},
        {"clock_synced": "yes"},
        {"pending_batches": -1},
        {"pending_batches": 2**31},  # the column is 32 bits; a larger count would be a 500 from the database, not a 422
        {"edge_version": ""},
        {"devices": "none"},
        {"devices": [{"device_id": "uno-1"}]},
        {"devices": [make_device_report("uno-1", "dep-1", [])] * 2},
        {"devices": [make_device_report("uno-1", "dep-1", [], link_state="plugged")]},
        {"devices": [make_device_report("uno-1", "dep-1", [make_stream_report("s1", 9, 0, 10)])]},
        {"devices": [make_device_report("uno-1", "dep-1", [make_stream_report("s1", 0, 9, 3, untimed=4)])]},
        {"devices": [make_device_report("uno-1", "dep-1", [make_stream_report("s1", 0, 9, 10)] * 2)]},
        {"devices": [make_device_report("uno-1", "dep-1", [make_stream_report(f"s{n}", 0, 1, 2) for n in range(heartbeat.MAX_STREAMS_PER_DEVICE + 1)])]},
        {"devices": [make_device_report(f"uno-{n}", "dep-1", []) for n in range(heartbeat.MAX_DEVICES + 1)]},
        {"backfill": [{"request_id": 1, "state": "paused", "resent": 0}]},
        {"config_error": {"config_version": "v2"}},
    ],
)
def test_a_snapshot_that_breaks_the_schema_is_refused(changes: dict):
    with pytest.raises(Rejection) as caught:
        parse(**changes)
    assert caught.value.status == 422


def test_not_a_number_is_not_json():
    with pytest.raises(Rejection, match="NaN"):
        heartbeat.parse_snapshot(b'{"pending_batches": NaN}')
