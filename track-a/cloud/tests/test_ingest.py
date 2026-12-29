"""The ingest service against a real TimescaleDB (TELEHEALTH_TEST_DATABASE_URL)."""

from __future__ import annotations

import gzip
import hashlib
import threading
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from fastapi.testclient import TestClient

from telehealth_cloud.app import create_app
from telehealth_cloud.batch import Rejection, parse_batch
from telehealth_cloud.config import Settings
from telehealth_cloud.fake_pi import make_batch, make_event, make_sample

from .conftest import CONTRACT_NOW, REPORTER, identity_headers

T0 = datetime(2026, 12, 8, 6, 0, 0, tzinfo=UTC)
NOW = T0 + timedelta(hours=1)
PATH = "/v1/telemetry/batches"


@pytest.fixture
def client(database_url: str, control_database_url: str, db: psycopg.Connection, control: psycopg.Connection) -> Iterator[TestClient]:
    settings = Settings(database_url=database_url, control_database_url=control_database_url, retry_after_s=3)
    with TestClient(create_app(settings, clock=lambda: NOW), headers=identity_headers()) as test_client:
        yield test_client


def count(db: psycopg.Connection, table: str, where: str = "true") -> int:
    row = db.execute(f"SELECT count(*) FROM {table} WHERE {where}").fetchone()
    return row[0]


def batch(batch_id: str, seqs: range, *, temp_c: float = 28.0, at_offset: int = 0, stream: str = "s1") -> bytes:
    records = [make_sample(stream, seq, T0 + timedelta(seconds=5 * seq + at_offset), temp_c=temp_c) for seq in seqs]
    return make_batch("uno-1", "dep-1", batch_id, NOW - timedelta(minutes=1), records)


def test_the_contract_example_is_stored_with_its_missing_and_zero_readings(
    database_url: str, control_database_url: str, db, control, contract_bytes: bytes
):
    settings = Settings(database_url=database_url, control_database_url=control_database_url)
    with TestClient(create_app(settings, clock=lambda: CONTRACT_NOW), headers=identity_headers()) as contract_client:
        reply = contract_client.post(PATH, content=contract_bytes)
    assert reply.status_code == 200
    receipt = reply.json()
    assert receipt["status"] == "accepted"
    assert receipt["batch_digest"] == hashlib.sha256(contract_bytes).hexdigest()
    assert (receipt["device_id"], receipt["deployment_id"], receipt["batch_id"]) == ("uno-018", "install-042", "batch-017")

    rows = {
        r[0]: r[1:]
        for r in db.execute(
            "SELECT metric_id, value, quality, error_code, time_basis, timeline_at FROM telemetry_point ORDER BY 1"
        )
    }
    assert rows["light_raw"][:2] == (0.0, "valid")
    assert rows["rh_pct"][:3] == (None, "missing", "SENSOR_TIMEOUT")
    assert rows["temp_c"][3] == "edge_received"
    assert rows["temp_c"][4] == datetime(2026, 11, 25, 6, 30, 0, tzinfo=UTC)
    assert rows["dust_raw"][:2] == (312.0, "valid")
    assert rows["co_raw"][:2] == (300.0, "valid")
    assert rows["sound_raw"][:2] == (42.0, "valid")


def sample_batch(batch_id: str, samples: list[dict]) -> bytes:
    return make_batch("uno-1", "dep-1", batch_id, NOW - timedelta(minutes=1), samples)


def test_dust_is_stored_like_the_other_metrics_and_move_the_latest_reading(client: TestClient, db):
    samples = [make_sample("s1", seq, T0 + timedelta(seconds=5 * seq), dust_raw=300 + seq) for seq in range(3)]
    assert client.post(PATH, content=sample_batch("b1", samples)).status_code == 200
    stored = dict(db.execute("SELECT seq, value FROM telemetry_point WHERE metric_id = 'dust_raw' ORDER BY 1"))
    assert stored == {0: 300.0, 1: 301.0, 2: 302.0}
    assert db.execute("SELECT value FROM latest_metric WHERE metric_id = 'dust_raw'").fetchone() == (302.0,)


def test_a_batch_from_a_pi_without_dust_and_co_is_still_accepted(client: TestClient, db):
    sample = make_sample("s1", 0, T0)
    del sample["metrics"]["dust_raw"], sample["metrics"]["co_raw"], sample["metrics"]["sound_raw"]
    reply = client.post(PATH, content=sample_batch("b1", [sample]))
    assert reply.status_code == 200
    assert {r[0] for r in db.execute("SELECT metric_id FROM telemetry_point")} == {"temp_c", "rh_pct", "light_raw"}
    assert db.execute("SELECT sample_count FROM stream_watermark").fetchone() == (1,)


def test_co_is_stored_like_the_other_metrics_and_moves_the_latest_reading(client: TestClient, db):
    samples = [make_sample("s1", seq, T0 + timedelta(seconds=5 * seq), co_raw=290 + seq) for seq in range(3)]
    assert client.post(PATH, content=sample_batch("b1", samples)).status_code == 200
    stored = dict(db.execute("SELECT seq, value FROM telemetry_point WHERE metric_id = 'co_raw' ORDER BY 1"))
    assert stored == {0: 290.0, 1: 291.0, 2: 292.0}
    assert db.execute("SELECT value FROM latest_metric WHERE metric_id = 'co_raw'").fetchone() == (292.0,)


def test_a_batch_from_a_pi_with_dust_but_without_co_is_still_accepted(client: TestClient, db):
    sample = make_sample("s1", 0, T0)
    del sample["metrics"]["co_raw"], sample["metrics"]["sound_raw"]
    assert client.post(PATH, content=sample_batch("b1", [sample])).status_code == 200
    assert {r[0] for r in db.execute("SELECT metric_id FROM telemetry_point")} == {"temp_c", "rh_pct", "light_raw", "dust_raw"}
    assert db.execute("SELECT count(*) FROM latest_metric WHERE metric_id = 'co_raw'").fetchone() == (0,)


def test_an_out_of_range_co_reading_marked_invalid_is_kept_but_never_the_latest(client: TestClient, db):
    good = make_sample("s1", 0, T0, co_raw=300)
    bad = make_sample("s1", 1, T0 + timedelta(seconds=5))
    bad["metrics"]["co_raw"] = {"value": 2000, "quality": "invalid"}
    assert client.post(PATH, content=sample_batch("b1", [good, bad])).status_code == 200
    kept = db.execute("SELECT metric_id, value, quality FROM telemetry_point WHERE seq = 1 AND quality = 'invalid'").fetchall()
    assert kept == [("co_raw", 2000.0, "invalid")]
    assert db.execute("SELECT value FROM latest_metric WHERE metric_id = 'co_raw'").fetchone() == (300.0,)


def test_an_out_of_range_dust_reading_marked_invalid_is_kept_but_never_the_latest(client: TestClient, db):
    good = make_sample("s1", 0, T0, dust_raw=300)
    bad = make_sample("s1", 1, T0 + timedelta(seconds=5))
    bad["metrics"]["dust_raw"] = {"value": 2000, "quality": "invalid"}
    assert client.post(PATH, content=sample_batch("b1", [good, bad])).status_code == 200
    kept = db.execute(
        "SELECT metric_id, value, quality FROM telemetry_point WHERE seq = 1 AND quality = 'invalid' ORDER BY 1"
    ).fetchall()
    assert kept == [("dust_raw", 2000.0, "invalid")]
    assert db.execute("SELECT value FROM latest_metric WHERE metric_id = 'dust_raw'").fetchone() == (300.0,)


def test_the_catalog_declares_dust_as_a_raw_count_never_a_mass_concentration(db):
    row = db.execute("SELECT name, unit, valid_min, valid_max, aggregation FROM metric_catalog WHERE metric_id = 'dust_raw'").fetchone()
    assert row == ("Dust (ADC count)", "raw_count", 0, 1023, ["min", "max", "avg"])


def test_the_catalog_holds_exactly_the_six_metrics_and_declares_co_as_a_raw_count_never_ppm(db):
    ids = {r[0] for r in db.execute("SELECT metric_id FROM metric_catalog")}
    assert ids == {"temp_c", "rh_pct", "light_raw", "dust_raw", "co_raw", "sound_raw"}
    row = db.execute("SELECT name, unit, valid_min, valid_max, aggregation FROM metric_catalog WHERE metric_id = 'co_raw'").fetchone()
    assert row == ("Carbon monoxide MQ-7 (ADC count)", "raw_count", 0, 1023, ["min", "max", "avg"])


def test_sound_is_stored_like_the_other_metrics_and_moves_the_latest_reading(client: TestClient, db):
    samples = [make_sample("s1", seq, T0 + timedelta(seconds=5 * seq), sound_raw=40 + seq) for seq in range(3)]
    assert client.post(PATH, content=sample_batch("b1", samples)).status_code == 200
    stored = dict(db.execute("SELECT seq, value FROM telemetry_point WHERE metric_id = 'sound_raw' ORDER BY 1"))
    assert stored == {0: 40.0, 1: 41.0, 2: 42.0}
    assert db.execute("SELECT value FROM latest_metric WHERE metric_id = 'sound_raw'").fetchone() == (42.0,)


def test_a_zero_sound_reading_is_a_valid_reading_and_a_null_one_is_stored_as_missing(client: TestClient, db):
    silent = make_sample("s1", 0, T0, sound_raw=0)
    lost = make_sample("s1", 1, T0 + timedelta(seconds=5), sound_raw=None)
    assert client.post(PATH, content=sample_batch("b1", [silent, lost])).status_code == 200
    rows = dict(
        (seq, row)
        for seq, *row in db.execute("SELECT seq, value, quality, error_code FROM telemetry_point WHERE metric_id = 'sound_raw'")
    )
    assert rows == {0: [0.0, "valid", None], 1: [None, "missing", "ADC_ERROR"]}
    assert db.execute("SELECT value FROM latest_metric WHERE metric_id = 'sound_raw'").fetchone() == (0.0,)


def test_a_batch_from_a_pi_with_the_first_five_metrics_but_without_sound_is_still_accepted(client: TestClient, db):
    sample = make_sample("s1", 0, T0)
    del sample["metrics"]["sound_raw"]
    assert client.post(PATH, content=sample_batch("b1", [sample])).status_code == 200
    assert {r[0] for r in db.execute("SELECT metric_id FROM telemetry_point")} == {
        "temp_c", "rh_pct", "light_raw", "dust_raw", "co_raw"
    }
    assert db.execute("SELECT count(*) FROM latest_metric WHERE metric_id = 'sound_raw'").fetchone() == (0,)


def test_an_out_of_range_sound_reading_marked_invalid_is_kept_but_never_the_latest(client: TestClient, db):
    good = make_sample("s1", 0, T0, sound_raw=42)
    bad = make_sample("s1", 1, T0 + timedelta(seconds=5))
    bad["metrics"]["sound_raw"] = {"value": 1024, "quality": "invalid"}
    assert client.post(PATH, content=sample_batch("b1", [good, bad])).status_code == 200
    kept = db.execute("SELECT metric_id, value, quality FROM telemetry_point WHERE seq = 1 AND quality = 'invalid'").fetchall()
    assert kept == [("sound_raw", 1024.0, "invalid")]
    assert db.execute("SELECT value FROM latest_metric WHERE metric_id = 'sound_raw'").fetchone() == (42.0,)


def test_the_catalog_declares_sound_as_a_raw_count_never_a_decibel_level(db):
    row = db.execute("SELECT name, unit, valid_min, valid_max, aggregation FROM metric_catalog WHERE metric_id = 'sound_raw'").fetchone()
    assert row == ("Sound level RMS (ADC count)", "raw_count", 0, 1023, ["min", "max", "avg"])


def test_a_resend_gets_the_same_receipt_and_adds_nothing(client: TestClient, db):
    body = batch("b1", range(4))
    first = client.post(PATH, content=body)
    again = client.post(PATH, content=gzip.compress(body), headers={"Content-Encoding": "gzip"})
    assert first.status_code == again.status_code == 200
    assert first.json() == again.json()
    assert count(db, "telemetry_point") == 24
    assert count(db, "batch_receipt") == count(db, "rule_outbox") == count(db, "batch_payload") == 1
    assert db.execute("SELECT sample_count FROM stream_watermark").fetchone() == (4,)


def test_a_batch_leaves_one_ingest_row_with_its_points_invalid_readings_and_delivery_delay(client: TestClient, db):
    good = [make_sample("s1", seq, T0 + timedelta(seconds=5 * seq)) for seq in range(2)]
    unsynced = make_sample("s1", 2, None, temp_c=None)  # no Pi clock: its six points carry no delivery delay
    assert client.post(PATH, content=sample_batch("b1", [*good, unsynced])).status_code == 200
    (row,) = db.execute(
        "SELECT received_at, device_id, deployment_id, point_count, invalid_count, latency_n, latency_sum_s, latency_max_s"
        " FROM ingest_batch"
    ).fetchall()
    # 18 points; the one missing temperature is the only non-valid one; 12 points carry the Pi's clock (the second
    # sample is 5 s younger than the first, and the batch arrived an hour after the first).
    assert row == (NOW, "uno-1", "dep-1", 18, 1, 12, 6 * 3600.0 + 6 * 3595.0, 3600.0)


def test_a_resend_adds_no_ingest_row_and_a_backfill_counts_only_the_points_it_inserted(client: TestClient, db):
    assert client.post(PATH, content=batch("b1", range(4))).status_code == 200
    assert client.post(PATH, content=batch("b1", range(4))).status_code == 200  # resend: same receipt, nothing new
    assert client.post(PATH, content=batch("b2", range(2, 6))).status_code == 200  # seq 2 and 3 are already stored
    assert db.execute("SELECT point_count FROM ingest_batch ORDER BY point_count").fetchall() == [(12,), (24,)]
    assert db.execute("SELECT sum(point_count) FROM ingest_batch").fetchone() == (count(db, "telemetry_point"),)


def test_a_refused_batch_leaves_no_ingest_row(client: TestClient, db):
    assert client.post(PATH, content=batch("b1", range(4))).status_code == 200
    assert client.post(PATH, content=batch("b2", range(3, 8), temp_c=50.0)).json()["reason"] == "record_conflict"
    assert count(db, "ingest_batch") == 1


def test_the_same_batch_id_with_other_content_is_409_and_writes_nothing(client: TestClient, db):
    assert client.post(PATH, content=batch("b1", range(4))).status_code == 200
    changed = client.post(PATH, content=batch("b1", range(4), temp_c=99.0))
    assert (changed.status_code, changed.json()["reason"]) == (409, "digest_conflict")
    # created_at is part of the body, so this is a different body under the same batch id
    moved = make_batch("uno-1", "dep-1", "b1", NOW - timedelta(minutes=2), [make_sample("s1", 0, T0)])
    assert client.post(PATH, content=moved).json()["reason"] == "digest_conflict"
    assert count(db, "telemetry_point") == 24
    assert db.execute("SELECT max(value) FROM telemetry_point WHERE metric_id = 'temp_c'").fetchone() == (28.0,)


def test_a_record_that_exists_with_other_content_rolls_the_whole_batch_back(client: TestClient, db):
    assert client.post(PATH, content=batch("b1", range(4))).status_code == 200
    clash = client.post(PATH, content=batch("b2", range(3, 8), temp_c=50.0))  # seq 3 exists with temp 28
    assert (clash.status_code, clash.json()["reason"]) == (409, "record_conflict")
    assert count(db, "batch_receipt") == 1
    assert count(db, "telemetry_point") == 24
    assert db.execute("SELECT sample_count, max_seq FROM stream_watermark").fetchone() == (4, 3)
    assert db.execute("SELECT value FROM latest_metric WHERE metric_id = 'temp_c'").fetchone() == (28.0,)


def test_a_sample_resent_with_another_metric_set_is_a_conflict(client: TestClient, db):
    assert client.post(PATH, content=batch("b1", range(2))).status_code == 200
    sample = make_sample("s1", 0, T0)
    del sample["metrics"]["rh_pct"]
    body = make_batch("uno-1", "dep-1", "b2", NOW - timedelta(minutes=1), [sample])
    assert client.post(PATH, content=body).json()["reason"] == "record_conflict"


def test_a_sample_resent_with_an_extra_metric_is_a_conflict_and_counts_nothing(client: TestClient, db):
    sample = make_sample("s1", 0, T0)
    del sample["metrics"]["rh_pct"]
    first = make_batch("uno-1", "dep-1", "b1", NOW - timedelta(minutes=1), [sample])
    assert client.post(PATH, content=first).status_code == 200
    clash = client.post(PATH, content=batch("b2", range(1)))  # seq 0 again, now with rh_pct
    assert (clash.status_code, clash.json()["reason"]) == (409, "record_conflict")
    assert count(db, "batch_receipt") == 1
    assert count(db, "telemetry_point") == 5
    assert db.execute("SELECT sample_count FROM stream_watermark").fetchone() == (1,)


def test_a_backfill_with_identical_records_stores_only_the_new_ones(client: TestClient, db):
    assert client.post(PATH, content=batch("b1", range(4))).status_code == 200
    backfill = client.post(PATH, content=batch("b2", range(2, 6)))  # seq 2, 3 repeat unchanged
    assert backfill.status_code == 200
    assert count(db, "telemetry_point") == 6 * 6
    assert db.execute("SELECT sample_count, min_seq, max_seq FROM stream_watermark").fetchone() == (6, 0, 5)
    assert count(db, "batch_receipt") == 2


def test_a_stream_that_spans_two_deployments_is_counted_in_each(client: TestClient, db, control):
    switch = T0 + timedelta(seconds=30)  # the UNO is moved from dep-1 to dep-2 and its stream carries on
    control.execute("UPDATE assignment SET valid_to = %s WHERE device_id = 'uno-1'", (switch,))
    control.execute(
        "INSERT INTO assignment (reporter_id, device_id, deployment_id, valid_from) VALUES (%s, 'uno-1', 'dep-2', %s)",
        (REPORTER, switch),
    )
    assert client.post(PATH, content=batch("b1", range(4))).status_code == 200  # seq 0..3, 0 to 15 s: dep-1
    later = [make_sample("s1", seq, T0 + timedelta(seconds=5 * seq)) for seq in range(6, 9)]  # 30 to 40 s: dep-2
    assert client.post(PATH, content=make_batch("uno-1", "dep-2", "b2", NOW - timedelta(minutes=1), later)).status_code == 200
    assert db.execute("SELECT deployment_id, sample_count FROM stream_watermark ORDER BY deployment_id").fetchall() == [
        ("dep-1", 4),
        ("dep-2", 3),
    ]


def test_samples_without_a_pi_clock_are_timed_by_the_first_acceptance(client: TestClient, db):
    no_clock = make_batch("uno-1", "dep-1", "b1", NOW - timedelta(minutes=1), [make_sample("s1", 0, None)])
    assert client.post(PATH, content=no_clock).status_code == 200
    basis, timeline_at, edge_at = db.execute("SELECT time_basis, timeline_at, edge_received_at FROM telemetry_point LIMIT 1").fetchone()
    assert (basis, timeline_at, edge_at) == ("cloud_received", NOW, None)
    assert count(db, "latest_metric") == 0  # the overview only follows Pi-timed readings


def test_the_overview_never_moves_back_when_an_older_batch_arrives_late(client: TestClient, db):
    assert client.post(PATH, content=batch("late-newer", range(10, 12))).status_code == 200
    assert client.post(PATH, content=batch("older", range(0, 2), temp_c=10.0)).status_code == 200
    assert db.execute("SELECT seq, value FROM latest_metric WHERE metric_id = 'temp_c'").fetchone() == (11, 28.0)


def test_events_are_stored_once_and_a_conflicting_event_is_refused(client: TestClient, db):
    event = make_event("e1", "usb_detached", "s1", T0)
    ok = make_batch("uno-1", "dep-1", "b1", NOW - timedelta(minutes=1), [event, make_sample("s1", 0, T0)])
    assert client.post(PATH, content=ok).status_code == 200
    again = make_batch("uno-1", "dep-1", "b2", NOW - timedelta(minutes=1), [event])
    assert client.post(PATH, content=again).status_code == 200
    assert count(db, "device_event") == 1
    other = make_batch("uno-1", "dep-1", "b3", NOW - timedelta(minutes=1), [make_event("e1", "boot", "s1", T0)])
    assert client.post(PATH, content=other).json()["reason"] == "record_conflict"
    assert count(db, "batch_receipt") == 2


def test_an_unknown_metric_refuses_the_whole_batch(client: TestClient, db):
    sample = make_sample("s1", 0, T0)
    sample["metrics"]["co2_ppm"] = {"value": 400, "quality": "valid"}
    body = make_batch("uno-1", "dep-1", "b1", NOW - timedelta(minutes=1), [make_sample("s1", 1, T0), sample])
    reply = client.post(PATH, content=body)
    assert (reply.status_code, reply.json()["status"], reply.json()["reason"]) == (422, "rejected", "unknown_metric")
    assert count(db, "batch_receipt") == count(db, "telemetry_point") == 0


def test_rejections_write_nothing(client: TestClient, db):
    assert client.post(PATH, content=b"{not json").status_code == 422
    expired = make_batch("uno-1", "dep-1", "b1", NOW - timedelta(days=8), [make_sample("s1", 0, T0)])
    assert client.post(PATH, content=expired).json()["reason"] == "retry_window_expired"
    oversized = client.post(PATH, content=b" " * ((1 << 20) + 1))
    assert (oversized.status_code, oversized.json()["reason"]) == (413, "payload_too_large")
    assert count(db, "batch_receipt") == 0


@pytest.mark.parametrize("escape", [rb"a\u0000b", rb"\ud800"])
def test_text_the_database_cannot_hold_is_422_and_writes_nothing(client: TestClient, db, escape: bytes):
    sample = make_sample("s1", 0, T0)
    sample["firmware_version"] = "@@"
    body = make_batch("uno-1", "dep-1", "b1", NOW - timedelta(minutes=1), [sample]).replace(b"@@", escape)
    reply = client.post(PATH, content=body)
    assert (reply.status_code, reply.json()["reason"]) == (422, "schema_violation")
    assert count(db, "batch_receipt") == count(db, "telemetry_point") == 0


def test_the_same_key_in_another_deployment_is_a_conflict_not_a_second_copy(client: TestClient, db):
    """Authorisation keeps a device in one deployment at a time, so this state cannot arrive over HTTP any more;
    the store still refuses it, which is what protects the data if a registry mistake ever allowed it."""
    assert client.post(PATH, content=batch("b1", range(2))).status_code == 200
    other = make_batch("uno-1", "dep-2", "b9", NOW - timedelta(minutes=1), [make_sample("s1", 0, T0)])
    with pytest.raises(Rejection) as refused:
        client.app.state.store.accept(parse_batch(other, None, NOW))
    assert refused.value.reason == "record_conflict"


def test_overload_answers_429_with_retry_after_and_the_blocked_request_still_completes(
    database_url: str, control_database_url: str, db, control
):
    settings = Settings(database_url=database_url, control_database_url=control_database_url, max_inflight=1, retry_after_s=7)
    with TestClient(create_app(settings, clock=lambda: NOW), headers=identity_headers()) as client:
        store = client.app.state.store
        entered, release = threading.Event(), threading.Event()
        original = store.accept

        def slow(parsed):
            entered.set()
            assert release.wait(10)
            return original(parsed)

        store.accept = slow
        results: list[int] = []
        holder = threading.Thread(target=lambda: results.append(client.post(PATH, content=batch("b1", range(2))).status_code))
        holder.start()
        assert entered.wait(10)
        refused = client.post(PATH, content=batch("b2", range(2)))
        release.set()
        holder.join(10)
    assert refused.status_code == 429 and refused.headers["Retry-After"] == "7"
    assert results == [200]


def test_an_unreachable_database_answers_503_with_retry_after(control_database_url: str, control):
    settings = Settings(
        database_url="postgresql://x:y@127.0.0.1:1/none",
        control_database_url=control_database_url,
        pool_timeout_s=0.3,
        retry_after_s=4,
    )
    with TestClient(create_app(settings, clock=lambda: NOW), headers=identity_headers()) as client:
        reply = client.post(PATH, content=batch("b1", range(1)))
        health = client.get("/healthz")
    assert reply.status_code == 503 and reply.headers["Retry-After"] == "4"
    assert health.status_code == 503
