"""The Pi's heartbeat: what it observes, what it does with the answer, how it waits (telehealth_edge/heartbeat.py)."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import timedelta

import pytest

from telehealth_edge import edgeconfig, identity
from telehealth_edge.config import Settings
from telehealth_edge.heartbeat import AnswerError, Heartbeat, build_snapshot, parse_answer
from telehealth_edge.ingest import Ingestor
from telehealth_edge.store import Store
from telehealth_edge.uplink import Response, Uplink

from .conftest import FakeClock, boot_line, rows, sample_line
from .test_uplink import Cloud, feed

SETTINGS = {"batch_period_s": 30, "heartbeat_period_s": 20, "backfill_records_per_min": 100}


@pytest.fixture
def bound(settings: Settings) -> Settings:
    return replace(settings, deployment_id="install-042", cloud_url="http://cloud.test")


@pytest.fixture
def collector(store: Store, bound: Settings, clock: FakeClock) -> Ingestor:
    ing = Ingestor(store, bound, clock, port="/dev/test-port")
    ing.start()
    ing.usb_attached()
    return ing


def answer(version: str = "edge-default-v1", settings: object = None, phase: int | None = 11, backfill: list | None = None) -> Response:
    return Response(
        200,
        {
            "status": "ok",
            "recorded": True,
            "config": {"config_version": version, "settings": SETTINGS if settings is None else settings},
            "report_phase_s": phase,
            "backfill": backfill or [],
            "ignored_devices": [],
        },
    )


class Beats:
    """Answers each heartbeat with the next scripted reply and keeps the bodies it was sent."""

    def __init__(self, *replies: Response | Exception) -> None:
        self.replies = list(replies)
        self.sent: list[dict] = []

    def __call__(self, path: str, body: bytes) -> Response:
        assert path == "/v1/heartbeat"
        self.sent.append(json.loads(body))
        reply = self.replies.pop(0) if self.replies else answer()
        if isinstance(reply, Exception):
            raise reply
        return reply


def heartbeat(store: Store, bound: Settings, clock: FakeClock, cloud: Beats) -> Heartbeat:
    return Heartbeat(store, bound, clock, post=cloud, jitter=lambda: 0.0)


def snapshot(store: Store, bound: Settings, clock: FakeClock) -> dict:
    return json.loads(build_snapshot(store, bound, clock))


def deliver(store: Store, bound: Settings, clock: FakeClock) -> None:
    Uplink(store, bound, clock, post=Cloud(), jitter=lambda: 0.0).run_once()


# -- what the Pi observes ------------------------------------------------------------------------


def test_a_snapshot_names_the_device_its_link_and_its_streams(collector: Ingestor, store: Store, bound: Settings, clock: FakeClock):
    collector.handle_line(boot_line(60000, "0.2.0", "dht22-ldr-r1"))
    feed(collector, clock, 0, 3)
    document = snapshot(store, bound, clock)

    assert document["schema"] == "envhealth.heartbeat.v1"
    assert document["sent_at"] == "2026-12-08T12:00:20Z" and document["clock_synced"] is True
    assert (document["applied_config_version"], document["config_error"], document["backfill"]) == (None, None, [])
    (device,) = document["devices"]
    assert (device["device_id"], device["deployment_id"], device["link_state"]) == ("uno-test", "install-042", "attached")
    assert device["last_received_at"] == "2026-12-08T12:00:20.000Z"
    assert (device["firmware_version"], device["sensor_revision"]) == ("0.2.0", "dht22-ldr-r1")
    assert device["streams"] == [{"stream_id": "serial-001", "first_seq": 0, "last_seq": 3, "delivered_count": 0, "untimed_count": 0}]


def test_only_what_the_cloud_accepted_counts_as_delivered_and_the_queue_is_reported(
    collector: Ingestor, store: Store, bound: Settings, clock: FakeClock
):
    collector.handle_line(boot_line())
    feed(collector, clock, 0, 3)
    deliver(store, bound, clock)
    feed(collector, clock, 4, 5)  # saved, not yet sent
    document = snapshot(store, bound, clock)
    assert document["devices"][0]["streams"][0]["delivered_count"] == 4 and document["devices"][0]["streams"][0]["last_seq"] == 5
    assert document["pending_batches"] == 0

    Uplink(store, bound, clock, post=Cloud(ConnectionError("down")), jitter=lambda: 0.0).run_once()  # frozen, not accepted
    document = snapshot(store, bound, clock)
    assert document["pending_batches"] == 1 and document["oldest_pending_at"] == "2026-12-08T12:00:30Z"
    assert document["devices"][0]["streams"][0]["delivered_count"] == 4


def test_samples_saved_while_the_clock_was_untrusted_are_counted_apart(collector: Ingestor, store: Store, bound: Settings, clock: FakeClock):
    collector.handle_line(boot_line())
    clock.set_synced(False)
    feed(collector, clock, 0, 2)
    clock.set_synced(True)
    feed(collector, clock, 3, 4)
    deliver(store, bound, clock)
    stream = snapshot(store, bound, clock)["devices"][0]["streams"][0]
    assert (stream["delivered_count"], stream["untimed_count"]) == (5, 3)


def test_without_a_trusted_clock_the_snapshot_says_so_and_gives_no_observation_time(collector: Ingestor, store: Store, bound: Settings, clock: FakeClock):
    collector.handle_line(boot_line())
    clock.set_synced(False)
    document = snapshot(store, bound, clock)
    assert document["clock_synced"] is False
    assert document["devices"][0]["observed_at"] is None and document["devices"][0]["link_state"] == "attached"


def test_the_link_follows_the_usb_state_the_collector_last_saw(collector: Ingestor, store: Store, bound: Settings, clock: FakeClock):
    collector.handle_line(boot_line())
    clock.advance(4)
    collector.heartbeat_if_due()
    device = snapshot(store, bound, clock)["devices"][0]
    assert (device["link_state"], device["observed_at"]) == ("attached", "2026-12-08T12:00:04Z")

    collector.usb_detached(reason="unplugged")
    assert snapshot(store, bound, clock)["devices"][0]["link_state"] == "disconnected"


def test_a_collector_that_stopped_or_fell_silent_says_nothing_about_the_link(collector: Ingestor, store: Store, bound: Settings, clock: FakeClock):
    collector.handle_line(boot_line())
    clock.advance(3 * bound.heartbeat_s + 1)  # the collector has not written its own heartbeat since
    device = snapshot(store, bound, clock)["devices"][0]
    assert (device["link_state"], device["observed_at"]) == ("unknown", None)

    collector.heartbeat_if_due()
    assert snapshot(store, bound, clock)["devices"][0]["link_state"] == "attached"
    collector.stop()
    assert snapshot(store, bound, clock)["devices"][0]["link_state"] == "unknown"


def test_a_stream_untouched_for_a_week_is_left_out_while_the_clock_is_trusted(collector: Ingestor, store: Store, bound: Settings, clock: FakeClock):
    collector.handle_line(boot_line())
    feed(collector, clock, 0, 1)
    clock.advance(6 * 86400)
    assert len(snapshot(store, bound, clock)["devices"][0]["streams"]) == 1
    clock.advance(2 * 86400)
    assert snapshot(store, bound, clock)["devices"][0]["streams"] == []


def test_the_newest_streams_are_reported_up_to_a_cap(collector: Ingestor, store: Store, bound: Settings, clock: FakeClock):
    for _ in range(40):  # every re-plug is a stream of its own
        collector.usb_attached()
        clock.advance(1)
        collector.handle_line(sample_line(0))
    streams = snapshot(store, bound, clock)["devices"][0]["streams"]
    assert len(streams) == 32 and streams[0]["stream_id"] == "serial-040"


def test_nothing_is_reported_about_a_device_when_no_deployment_is_set(ingestor: Ingestor, store: Store, bound: Settings, clock: FakeClock):
    ingestor.handle_line(boot_line())
    assert snapshot(store, replace(bound, deployment_id=None), clock)["devices"] == []


# -- what the Pi does with the answer ------------------------------------------------------------


def test_the_first_answer_is_applied_and_the_next_beat_reports_it(collector: Ingestor, store: Store, bound: Settings, clock: FakeClock):
    cloud = Beats()
    beat = heartbeat(store, bound, clock, cloud)
    beat.run_once()
    beat.run_once()
    assert cloud.sent[0]["applied_config_version"] is None
    assert cloud.sent[1]["applied_config_version"] == "edge-default-v1" and cloud.sent[1]["config_error"] is None
    applied = edgeconfig.read(store.conn)
    assert (applied.config_version, applied.phase_s, dict(applied.settings)) == ("edge-default-v1", 11, SETTINGS)


def test_a_version_the_pi_refuses_is_reported_and_the_old_settings_keep_running(collector: Ingestor, store: Store, bound: Settings, clock: FakeClock):
    cloud = Beats(answer("edge-v1"), answer("edge-v2", {**SETTINGS, "batch_period_s": 1}), answer("edge-v2", {**SETTINGS, "batch_period_s": 1}), answer("edge-v3"))
    beat = heartbeat(store, bound, clock, cloud)
    for _ in range(5):
        beat.run_once()
    assert [(s["applied_config_version"], s["config_error"]) for s in cloud.sent] == [
        (None, None),
        ("edge-v1", None),
        ("edge-v1", {"config_version": "edge-v2", "reason": "batch_period_s must be an integer from 5 to 3600, got 1"}),
        ("edge-v1", {"config_version": "edge-v2", "reason": "batch_period_s must be an integer from 5 to 3600, got 1"}),
        ("edge-v3", None),
    ]


@pytest.mark.parametrize(
    "version,desired",
    [("版" * 129, {**SETTINGS, "batch_period_s": 90}), ("edge-v2", {**SETTINGS, "batch_period_s": "x" * 1000})],
)
def test_refusals_fit_the_heartbeat_contract_without_replacing_settings(
    store: Store, bound: Settings, clock: FakeClock, version: str, desired: dict[str, object]
) -> None:
    beat = heartbeat(store, bound, clock, Beats(answer("edge-v1"), answer(version, desired)))
    beat.run_once()
    beat.run_once()

    document = snapshot(store, bound, clock)
    assert document["applied_config_version"] == "edge-v1"
    assert document["config_error"]["config_version"] == version[:128]
    assert 1 <= len(document["config_error"]["reason"]) <= 128
    assert edgeconfig.read(store.conn).batch_period_s(0) == SETTINGS["batch_period_s"]


def test_legacy_oversized_configuration_does_not_poison_the_heartbeat(store: Store, bound: Settings, clock: FakeClock) -> None:
    store.conn.execute(
        "UPDATE edge_config SET config_version = ?, error_version = ?, error_reason = ?",
        ("x" * 129, "y" * 129, "z" * 129),
    )
    document = snapshot(store, bound, clock)
    assert document["applied_config_version"] is None
    assert document["config_error"] == {"config_version": "y" * 128, "reason": "z" * 128}


def test_backfill_requests_become_jobs_once_and_end_when_the_cloud_stops_listing_them(collector: Ingestor, store: Store, bound: Settings, clock: FakeClock):
    listed = [{"request_id": 7, "device_id": "uno-test", "deployment_id": "install-042", "stream_id": "serial-001", "from_seq": 0, "to_seq": 9}]
    cloud = Beats(answer(backfill=listed), answer(backfill=listed), answer(backfill=[]))
    beat = heartbeat(store, bound, clock, cloud)
    beat.run_once()
    beat.run_once()
    assert rows(store, "SELECT request_id, deployment_id FROM backfill_jobs") == [{"request_id": 7, "deployment_id": "install-042"}]
    assert cloud.sent[1]["backfill"] == [{"request_id": 7, "state": "queued", "resent": 0}]
    beat.run_once()
    assert rows(store, "SELECT state FROM backfill_jobs") == [{"state": "cancelled"}]
    beat.run_once()
    assert cloud.sent[3]["backfill"] == []


@pytest.mark.parametrize("entry", [{}, {"deployment_id": ""}, {"deployment_id": 1}])
def test_backfill_answer_requires_a_nonempty_deployment(entry: dict[str, object]) -> None:
    request = {"request_id": 7, "device_id": "uno-test", "stream_id": "serial-001", "from_seq": 0, "to_seq": 9, **entry}
    with pytest.raises(AnswerError):
        parse_answer(answer(backfill=[request]).body)


def test_an_answer_that_is_not_the_contract_changes_nothing_and_is_retried(collector: Ingestor, store: Store, bound: Settings, clock: FakeClock):
    bad = [
        Response(200, {}),
        Response(200, {"status": "ok", "config": "edge-v2"}),
        Response(200, {"status": "ok", "config": {"config_version": "", "settings": SETTINGS}}),
        Response(200, {"status": "ok", "config": {"config_version": "edge-v2", "settings": SETTINGS}, "backfill": [{"request_id": "7"}]}),
        Response(200, {"status": "ok", "config": {"config_version": "edge-v2", "settings": SETTINGS}, "report_phase_s": -1}),
        answer(backfill=[{"request_id": 1, "device_id": "d", "deployment_id": "dep", "stream_id": "s", "from_seq": 5, "to_seq": 1}]),
    ]
    beat = heartbeat(store, bound, clock, Beats(*bad))
    for _ in bad:
        assert beat.run_once() == 1.0  # a failure: back off, nothing applied
        assert edgeconfig.read(store.conn).config_version is None
        assert rows(store, "SELECT COUNT(*) AS n FROM backfill_jobs")[0]["n"] == 0
        beat._failures = 0  # noqa: SLF001 - the point is each answer alone, not the growing wait
    with pytest.raises(AnswerError):
        parse_answer({"status": "ok"})


# -- when the next beat is ------------------------------------------------------------------------


def test_after_a_beat_the_wait_is_the_configured_period_aimed_at_the_phase(collector: Ingestor, store: Store, bound: Settings, clock: FakeClock):
    beat = heartbeat(store, bound, clock, Beats(answer(phase=7)))
    wait = beat.run_once()  # the configuration (20 s period, phase 7) arrives with this answer
    ahead = (clock.now() + timedelta(seconds=wait)).timestamp()
    assert 0.99 < wait <= 20.0 and ahead % 20 == pytest.approx(7 % 20, abs=1e-6)


def test_before_any_configuration_the_wait_is_the_environment_period(collector: Ingestor, store: Store, bound: Settings, clock: FakeClock):
    clock.set_synced(False)
    beat = heartbeat(store, replace(bound, heartbeat_interval_s=45.0), clock, Beats(answer(phase=None)))
    assert beat.run_once() == 20.0  # applied now, and the answer's period is the one that counts


def test_failures_back_off_and_a_success_starts_over(collector: Ingestor, store: Store, bound: Settings, clock: FakeClock):
    cloud = Beats(ConnectionError("down"), ConnectionError("down"), Response(503, {"reason": "database_unavailable"}, 30.0), Response(403, {"reason": "reporter_not_active"}), answer(), ConnectionError("down"))
    beat = heartbeat(store, bound, clock, cloud)
    waits = [beat.run_once() for _ in range(4)]
    assert waits == [1.0, 2.0, 30.0, 8.0]  # the cloud's own Retry-After wins; otherwise doubling
    assert beat.run_once() > 0 and beat._failures == 0  # noqa: SLF001
    assert beat.run_once() == 1.0


def test_the_wait_after_a_failure_never_exceeds_five_minutes_before_jitter(collector: Ingestor, store: Store, bound: Settings, clock: FakeClock):
    beat = heartbeat(store, bound, clock, Beats(*[ConnectionError("down")] * 30))
    assert max(beat.run_once() for _ in range(30)) == 300.0


def test_a_beat_is_not_queued_while_the_cloud_is_away(collector: Ingestor, store: Store, bound: Settings, clock: FakeClock):
    cloud = Beats(ConnectionError("down"), ConnectionError("down"), answer())
    beat = heartbeat(store, bound, clock, cloud)
    for _ in range(3):
        beat.run_once()
        clock.advance(10)
    assert [s["sent_at"] for s in cloud.sent] == ["2026-12-08T12:00:00Z", "2026-12-08T12:00:10Z", "2026-12-08T12:00:20Z"]


def test_it_needs_a_cloud_url_and_an_identity_for_https(store: Store, settings: Settings, clock: FakeClock, tmp_path):
    with pytest.raises(ValueError, match="cloud URL"):
        Heartbeat(store, settings, clock)
    with pytest.raises(identity.IdentityError, match="enroll"):
        Heartbeat(store, replace(settings, cloud_url="https://device.test:8443", identity_dir=tmp_path / "none"), clock)
