from __future__ import annotations

import json

from telehealth_edge.ingest import Ingestor
from telehealth_edge.store import Store

from .conftest import FakeClock, boot_line, rows, sample_line


def test_boot_then_samples_share_one_stream_with_device_metadata(ingestor: Ingestor, store: Store, clock: FakeClock):
    ingestor.handle_line(boot_line(5000))
    for seq in range(3):
        clock.advance(5)
        ingestor.handle_line(sample_line(seq))

    streams = rows(store, "SELECT * FROM streams")
    assert [(s["stream_id"], s["open_reason"], s["interval_ms"], s["config_version"]) for s in streams] == [
        ("serial-001", "boot", 5000, "sample-5s-v1")
    ]
    samples = rows(store, "SELECT * FROM samples ORDER BY id")
    assert [s["seq"] for s in samples] == [0, 1, 2]
    assert {s["stream_id"] for s in samples} == {"serial-001"}
    assert samples[0]["firmware_version"] == "0.5.1" and samples[0]["sensor_revision"] == "dht22-ldr-gp2y-mq7-max4466-r5"
    assert samples[0]["edge_received_at"] == "2026-12-08T12:00:05.000Z"
    assert samples[0]["time_quality"] == "synced"


def test_every_accepted_sample_links_to_its_raw_line(ingestor: Ingestor, store: Store):
    ingestor.handle_line(boot_line())
    raw = sample_line(0, temp=28.5)
    ingestor.handle_line(raw)

    row = rows(store, "SELECT s.seq, r.raw, r.status FROM samples s JOIN raw_lines r ON r.id = s.raw_line_id")[0]
    assert bytes(row["raw"]) == raw and row["status"] == "accepted"


def test_one_failed_probe_keeps_the_other_metrics_and_light_zero(ingestor: Ingestor, store: Store):
    ingestor.handle_line(boot_line())
    ingestor.handle_line(sample_line(0, temp=None, rh=None, light=0))

    row = rows(store, "SELECT * FROM samples")[0]
    assert (row["temp_c"], row["temp_quality"]) == (None, "missing")
    assert (row["rh_pct"], row["rh_quality"]) == (None, "missing")
    assert (row["light_raw"], row["light_quality"]) == (0, "valid")


def test_dust_and_co_are_stored_with_their_quality(ingestor: Ingestor, store: Store):
    ingestor.handle_line(boot_line())
    ingestor.handle_line(sample_line(0, dust=0, co=300))

    row = rows(store, "SELECT * FROM samples")[0]
    assert (row["dust_raw"], row["dust_quality"]) == (0, "valid")
    assert (row["co_raw"], row["co_quality"]) == (300, "valid")


def test_a_v2_line_without_dust_and_co_is_still_stored_and_leaves_no_stream_gap(
    ingestor: Ingestor, store: Store, clock: FakeClock
):
    ingestor.handle_line(boot_line(5000, "0.2.0", "dht22-ldr-r1"))
    for seq in range(3):
        clock.advance(5)
        ingestor.handle_line(sample_line(seq, legacy=True))

    assert rows(store, "SELECT status FROM raw_lines WHERE status = 'rejected'") == []
    stored = rows(
        store,
        "SELECT seq, light_quality, dust_raw, dust_quality, co_raw, co_quality, sound_raw, sound_quality"
        " FROM samples ORDER BY id",
    )
    assert [r["seq"] for r in stored] == [0, 1, 2]
    # Never reported (NULL quality) is not a failed read ('missing').
    assert {(r["dust_raw"], r["dust_quality"], r["co_raw"], r["co_quality"]) for r in stored} == {(None, None, None, None)}
    assert {(r["sound_raw"], r["sound_quality"]) for r in stored} == {(None, None)}
    assert {r["light_quality"] for r in stored} == {"valid"}
    assert rows(store, "SELECT COUNT(*) AS n FROM streams")[0]["n"] == 1


def test_a_failed_co_read_is_missing_and_isolated(ingestor: Ingestor, store: Store):
    ingestor.handle_line(boot_line())
    ingestor.handle_line(sample_line(0, co=None))

    row = rows(store, "SELECT * FROM samples")[0]
    assert (row["co_raw"], row["co_quality"]) == (None, "missing")
    assert (row["dust_raw"], row["dust_quality"]) == (312, "valid")
    assert (row["temp_quality"], row["rh_quality"], row["light_quality"]) == ("valid", "valid", "valid")


def test_out_of_range_co_keeps_the_raw_value_and_is_invalid(ingestor: Ingestor, store: Store):
    ingestor.handle_line(boot_line())
    ingestor.handle_line(sample_line(0, co=1024))
    ingestor.handle_line(sample_line(1, co=-1))

    stored = rows(store, "SELECT co_raw, co_quality FROM samples ORDER BY id")
    assert [(r["co_raw"], r["co_quality"]) for r in stored] == [(1024, "invalid"), (-1, "invalid")]


def test_sound_is_stored_with_its_quality_and_zero_is_a_reading(ingestor: Ingestor, store: Store):
    ingestor.handle_line(boot_line())
    ingestor.handle_line(sample_line(0, sound=42))
    ingestor.handle_line(sample_line(1, sound=0))

    stored = rows(store, "SELECT sound_raw, sound_quality FROM samples ORDER BY id")
    assert [(r["sound_raw"], r["sound_quality"]) for r in stored] == [(42, "valid"), (0, "valid")]


def test_a_failed_sound_read_is_missing_and_isolated(ingestor: Ingestor, store: Store):
    ingestor.handle_line(boot_line())
    ingestor.handle_line(sample_line(0, sound=None))

    row = rows(store, "SELECT * FROM samples")[0]
    assert (row["sound_raw"], row["sound_quality"]) == (None, "missing")
    assert (row["dust_quality"], row["co_quality"]) == ("valid", "valid")
    assert (row["temp_quality"], row["rh_quality"], row["light_quality"]) == ("valid", "valid", "valid")


def test_out_of_range_sound_keeps_the_raw_value_and_is_invalid(ingestor: Ingestor, store: Store):
    ingestor.handle_line(boot_line())
    ingestor.handle_line(sample_line(0, sound=1024))

    row = rows(store, "SELECT sound_raw, sound_quality FROM samples")[0]
    assert (row["sound_raw"], row["sound_quality"]) == (1024, "invalid")


def test_a_firmware_0_4_0_line_without_sound_is_stored_with_sound_not_reported(ingestor: Ingestor, store: Store):
    ingestor.handle_line(boot_line(5000, "0.4.0", "dht22-ldr-gp2y-mq7-r3"))
    ingestor.handle_line(sample_line(0, legacy_v4=True))

    row = rows(store, "SELECT * FROM samples")[0]
    assert (row["sound_raw"], row["sound_quality"]) == (None, None)
    assert (row["dust_quality"], row["co_quality"]) == ("valid", "valid")
    assert rows(store, "SELECT status FROM raw_lines WHERE status = 'rejected'") == []


def test_out_of_range_reading_is_stored_raw_and_flagged_invalid(ingestor: Ingestor, store: Store):
    ingestor.handle_line(boot_line())
    ingestor.handle_line(sample_line(0, temp=999.0))

    row = rows(store, "SELECT temp_c, temp_quality FROM samples")[0]
    assert (row["temp_c"], row["temp_quality"]) == (999.0, "invalid")


def test_bad_lines_are_kept_with_reasons_and_collection_continues(ingestor: Ingestor, store: Store):
    ingestor.handle_line(boot_line())
    ingestor.handle_line(sample_line(0))
    ingestor.handle_line(b'{"type":"sample","seq":1,"uptime_ms":10000,"temp_c":2')
    ingestor.handle_line(b"\xff\xfe not text")
    ingestor.handle_line(b'{"type":"sample","seq":1,"uptime_ms":1}')
    ingestor.handle_line(b"x" * 600, too_long=True)
    ingestor.handle_line(sample_line(1))

    rejected = rows(store, "SELECT raw, reject_reason FROM raw_lines WHERE status = 'rejected' ORDER BY id")
    assert [r["reject_reason"] for r in rejected] == [
        "invalid_json",
        "invalid_utf8",
        "missing_field:temp_c",
        "line_too_long",
    ]
    assert bytes(rejected[1]["raw"]) == b"\xff\xfe not text"
    assert [s["seq"] for s in rows(store, "SELECT seq FROM samples ORDER BY id")] == [0, 1]


def test_blank_lines_are_ignored(ingestor: Ingestor, store: Store):
    ingestor.handle_line(b"")
    ingestor.handle_line(b"  \r")
    assert rows(store, "SELECT COUNT(*) AS n FROM raw_lines")[0]["n"] == 0


def test_two_boot_lines_in_a_row_open_two_streams(ingestor: Ingestor, store: Store):
    ingestor.handle_line(boot_line())
    ingestor.handle_line(boot_line())
    ingestor.handle_line(sample_line(0))

    counts = rows(
        store,
        "SELECT st.stream_id, COUNT(sa.id) AS n FROM streams st"
        " LEFT JOIN samples sa ON sa.stream_id = st.stream_id GROUP BY st.stream_id ORDER BY st.stream_no",
    )
    assert [(c["stream_id"], c["n"]) for c in counts] == [("serial-001", 0), ("serial-002", 1)]


def test_reboot_reuses_seq_without_overwriting_older_rows(ingestor: Ingestor, store: Store, clock: FakeClock):
    ingestor.handle_line(boot_line())
    ingestor.handle_line(sample_line(0, temp=20.0))
    ingestor.handle_line(sample_line(1, temp=21.0))
    clock.advance(30)
    ingestor.handle_line(boot_line())
    ingestor.handle_line(sample_line(0, temp=30.0))

    samples = rows(store, "SELECT stream_id, seq, temp_c FROM samples ORDER BY id")
    assert samples == [
        {"stream_id": "serial-001", "seq": 0, "temp_c": 20.0},
        {"stream_id": "serial-001", "seq": 1, "temp_c": 21.0},
        {"stream_id": "serial-002", "seq": 0, "temp_c": 30.0},
    ]
    assert [e["event_type"] for e in rows(store, "SELECT event_type FROM events WHERE event_type = 'device_boot'")] == [
        "device_boot",
        "device_boot",
    ]


def test_seq_rollback_without_boot_opens_a_new_uncertain_stream(ingestor: Ingestor, store: Store):
    ingestor.handle_line(boot_line(60000))
    for seq in range(3):
        ingestor.handle_line(sample_line(seq))
    ingestor.handle_line(sample_line(0, temp=31.0))

    streams = rows(store, "SELECT stream_id, open_reason, interval_ms FROM streams ORDER BY stream_no")
    assert [(s["stream_id"], s["open_reason"], s["interval_ms"]) for s in streams] == [
        ("serial-001", "boot", 60000),
        ("serial-002", "seq_rollback", 60000),
    ]
    event = rows(store, "SELECT stream_id, detail FROM events WHERE event_type = 'seq_rollback'")[0]
    assert event["stream_id"] == "serial-002"
    assert json.loads(event["detail"]) == {
        "previous_last_seq": 2,
        "previous_stream_id": "serial-001",
        "seq": 0,
        "uncertain": True,
    }
    assert len(rows(store, "SELECT 1 FROM samples")) == 4


def test_sample_before_any_boot_opens_a_port_open_stream_without_metadata(ingestor: Ingestor, store: Store):
    ingestor.handle_line(sample_line(41))

    stream = rows(store, "SELECT * FROM streams")[0]
    assert stream["open_reason"] == "port_open"
    assert (stream["firmware_version"], stream["interval_ms"]) == (None, None)


def test_unplug_leaves_the_half_line_and_reconnect_starts_a_new_stream(
    ingestor: Ingestor, store: Store, clock: FakeClock
):
    ingestor.handle_line(boot_line())
    ingestor.handle_line(sample_line(0))
    ingestor.handle_line(sample_line(1))

    clock.advance(30)
    ingestor.usb_detached(b'{"type":"sample","seq":2,"upt', "read failed")
    clock.advance(30)
    ingestor.usb_attached()
    ingestor.handle_line(sample_line(2))  # the UNO did not reset; seq carries on

    types = [e["event_type"] for e in rows(store, "SELECT event_type FROM events ORDER BY id")]
    assert types == ["collector_start", "usb_attached", "device_boot", "usb_detached", "usb_attached"]
    truncated = rows(store, "SELECT raw, reject_reason, stream_id FROM raw_lines WHERE status = 'rejected'")[0]
    assert truncated["reject_reason"] == "truncated_line" and truncated["stream_id"] == "serial-001"
    reasons = rows(store, "SELECT stream_id, open_reason FROM streams ORDER BY stream_no")
    assert [(r["stream_id"], r["open_reason"]) for r in reasons] == [("serial-001", "boot"), ("serial-002", "port_open")]
    assert [(s["stream_id"], s["seq"]) for s in rows(store, "SELECT stream_id, seq FROM samples ORDER BY id")] == [
        ("serial-001", 0),
        ("serial-001", 1),
        ("serial-002", 2),
    ]


def test_unsynced_clock_stores_no_timestamp_and_records_the_transition(
    store: Store, settings, clock: FakeClock
):
    clock.set_synced(False)
    ing = Ingestor(store, settings, clock, port="p")
    ing.start()
    ing.usb_attached()
    ing.handle_line(boot_line())
    ing.handle_line(sample_line(0))
    clock.advance(5)
    clock.set_synced(True)
    ing.handle_line(sample_line(1))

    samples = rows(store, "SELECT edge_received_at, time_quality, mono_ms FROM samples ORDER BY id")
    assert samples[0]["edge_received_at"] is None and samples[0]["time_quality"] == "unsynced"
    assert samples[1]["edge_received_at"] is not None and samples[1]["time_quality"] == "synced"
    assert samples[0]["mono_ms"] < samples[1]["mono_ms"]
    clock_events = [e["event_type"] for e in rows(store, "SELECT event_type FROM events WHERE event_type LIKE 'clock_%' ORDER BY id")]
    assert clock_events == ["clock_unsynced", "clock_synced"]


def test_failed_write_is_not_saved_and_does_not_move_the_stream_state(ingestor: Ingestor, store: Store):
    ingestor.handle_line(boot_line())
    ingestor.handle_line(sample_line(0))
    store.conn.execute(
        "CREATE TEMP TRIGGER fail_five BEFORE INSERT ON samples WHEN NEW.seq = 5"
        " BEGIN SELECT RAISE(ABORT, 'disk full'); END"
    )

    assert ingestor.handle_line(sample_line(5)) is False
    assert ingestor.write_errors == 1
    # boot + sample 0 only: the failed line's raw row was rolled back with its sample
    assert rows(store, "SELECT COUNT(*) AS n FROM raw_lines")[0]["n"] == 2

    # If the failed seq 5 had been remembered, seq 1 would now look like a rollback.
    assert ingestor.handle_line(sample_line(1)) is True
    assert ingestor.handle_line(sample_line(3)) is True
    assert [s["seq"] for s in rows(store, "SELECT seq FROM samples ORDER BY id")] == [0, 1, 3]
    assert len(rows(store, "SELECT 1 FROM streams")) == 1
    assert rows(store, "SELECT COUNT(*) AS n FROM events WHERE event_type = 'seq_rollback'")[0]["n"] == 0


def test_reconnect_never_reuses_the_old_stream_even_if_the_attach_event_cannot_be_written(
    ingestor: Ingestor, store: Store
):
    ingestor.handle_line(boot_line())
    ingestor.handle_line(sample_line(0))
    ingestor.usb_detached()
    store.conn.execute(
        "CREATE TEMP TRIGGER fail_attach BEFORE INSERT ON events WHEN NEW.event_type = 'usb_attached'"
        " BEGIN SELECT RAISE(ABORT, 'disk full'); END"
    )

    assert ingestor.usb_attached() is False
    store.conn.execute("DROP TRIGGER fail_attach")
    ingestor.handle_line(sample_line(1))  # same seq run, but a new connection

    streams = rows(store, "SELECT stream_id, open_reason FROM streams ORDER BY stream_no")
    assert [(s["stream_id"], s["open_reason"]) for s in streams] == [("serial-001", "boot"), ("serial-002", "port_open")]
    ingestor.heartbeat_if_due()  # the state row catches up on the next successful write
    assert rows(store, "SELECT usb_state FROM collector_state")[0]["usb_state"] == "attached"


def test_restart_after_kill_is_recorded_as_an_unclean_previous_run(store: Store, settings, clock: FakeClock):
    first = Ingestor(store, settings, clock, port="p")
    first.start()  # never stopped: simulates kill -9
    second = Ingestor(store, settings, clock, port="p")
    second.start()
    second.stop()
    third = Ingestor(store, settings, clock, port="p")
    third.start()

    starts = rows(store, "SELECT detail FROM events WHERE event_type = 'collector_start' ORDER BY id")
    assert [json.loads(s["detail"])["previous_run"] for s in starts] == ["none", "unclean", "clean"]


def test_state_row_reports_running_and_usb(ingestor: Ingestor, store: Store):
    state = rows(store, "SELECT running, usb_state, origin, port FROM collector_state")[0]
    assert state == {"running": 1, "usb_state": "attached", "origin": "simulation", "port": "/dev/test-port"}

    ingestor.stop()
    state = rows(store, "SELECT running, usb_state FROM collector_state")[0]
    assert state == {"running": 0, "usb_state": "unknown"}
