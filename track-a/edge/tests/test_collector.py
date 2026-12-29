"""Collector against a pty that plays scenario files, like a UNO behind a by-id link."""

from __future__ import annotations

import sqlite3
import sys
import threading
import time
from pathlib import Path

import pytest

from telehealth_edge.clock import SystemClock
from telehealth_edge.collector import run_collector
from telehealth_edge.config import Settings
from telehealth_edge.ingest import Ingestor
from telehealth_edge.replay import VirtualPort, parse_scenario, play

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="needs pty")

SCENARIOS = Path(__file__).parent.parent / "scenarios"


def query(db: Path, sql: str) -> list[sqlite3.Row]:
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def wait_for(predicate, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if predicate():
                return
        except sqlite3.OperationalError:
            pass  # the collector has created the database file but not its tables yet
        time.sleep(0.02)
    raise AssertionError("condition not met in time")


def run_scenario(tmp_path: Path, scenario: str, *, speed: float = 500.0) -> Path:
    """Replay a scenario through a virtual port into a fresh database; return the database path."""
    settings = Settings(
        db_path=tmp_path / "telehealth.db",
        device_id="uno-sim",
        origin="simulation",
        clock_mode="synced",
        serial_port=str(tmp_path / "uno"),
    )
    port = VirtualPort(tmp_path / "uno")
    port.plug()
    stop = threading.Event()
    collector = threading.Thread(
        target=run_collector, args=(settings, stop), kwargs={"clock": SystemClock("synced"), "retry_s": 0.02}
    )
    collector.start()
    try:
        wait_for(lambda: settings.db_path.exists() and query(settings.db_path, "SELECT 1 FROM collector_state WHERE usb_state = 'attached'"))
        play(parse_scenario(scenario), port, speed=speed)
        # `play` closes the port at the end; the collector then records the unplug.
        detaches = 1 + scenario.count("@unplug")  # the scripted ones plus the final close
        wait_for(
            lambda: query(settings.db_path, "SELECT COUNT(*) AS n FROM events WHERE event_type = 'usb_detached'")[0]["n"]
            >= detaches
        )
    finally:
        stop.set()
        collector.join(timeout=5)
    assert not collector.is_alive()
    return settings.db_path


BOOT = '{"type":"boot","firmware_version":"0.5.1","sensor_revision":"dht22-ldr-gp2y-mq7-max4466-r5","interval_ms":1000}'


def sample(seq: int) -> str:
    return f'{{"type":"sample","seq":{seq},"uptime_ms":{(seq + 1) * 1000},"temp_c":28.0,"rh_pct":65.0,"light_raw":512,"dust_raw":312,"co_raw":300,"sound_raw":12}}'


def test_lines_flow_through_the_pty_into_sqlite(tmp_path: Path):
    db = run_scenario(tmp_path, "\n".join([BOOT, sample(0), sample(1), sample(2)]))

    assert [r["seq"] for r in query(db, "SELECT seq FROM samples ORDER BY id")] == [0, 1, 2]
    stream = query(db, "SELECT open_reason, origin, port FROM streams")[0]
    assert (stream["open_reason"], stream["origin"]) == ("boot", "simulation")
    assert stream["port"].endswith("/uno")
    assert query(db, "SELECT COUNT(*) AS n FROM events WHERE event_type = 'collector_stop'")[0]["n"] == 1


def test_corrupt_and_truncated_lines_do_not_stop_collection(tmp_path: Path):
    scenario = "\n".join(
        [
            BOOT,
            sample(0),
            "this is not json",
            '{"type":"sample","seq":1,"uptime_ms":2000,"temp_c":2',
            sample(1),
            sample(2),
        ]
    )
    db = run_scenario(tmp_path, scenario)

    assert [r["seq"] for r in query(db, "SELECT seq FROM samples ORDER BY id")] == [0, 1, 2]
    reasons = [r["reject_reason"] for r in query(db, "SELECT reject_reason FROM raw_lines WHERE status = 'rejected' ORDER BY id")]
    assert reasons == ["invalid_json", "invalid_json"]


def test_a_slow_collector_still_reads_everything_sent_before_the_final_unplug(tmp_path: Path, monkeypatch):
    handle_line = Ingestor.handle_line

    def slow(self, *args, **kwargs):
        time.sleep(0.05)  # lines pile up in the pty while the collector works on the previous one
        return handle_line(self, *args, **kwargs)

    monkeypatch.setattr(Ingestor, "handle_line", slow)
    db = run_scenario(tmp_path, "\n".join([BOOT, sample(0), sample(1), sample(2)]))

    assert [r["seq"] for r in query(db, "SELECT seq FROM samples ORDER BY id")] == [0, 1, 2]


def test_unplug_and_replug_keep_old_rows_and_open_a_new_stream(tmp_path: Path):
    scenario = "\n".join(
        # The sleep after @partial lets the collector read the half line before the unplug hangs the pty up.
        [BOOT, sample(0), sample(1), '@partial {"type":"sample","seq":2,"upt', "@sleep 2", "@unplug", "@sleep 0.5", "@plug", BOOT, sample(0), sample(1)]
    )
    db = run_scenario(tmp_path, scenario, speed=10.0)  # slow enough for the collector to notice the unplug

    samples = [(r["stream_id"], r["seq"]) for r in query(db, "SELECT stream_id, seq FROM samples ORDER BY id")]
    assert samples == [("serial-001", 0), ("serial-001", 1), ("serial-002", 0), ("serial-002", 1)]
    events = [r["event_type"] for r in query(db, "SELECT event_type FROM events ORDER BY id")]
    assert events[:2] == ["collector_start", "usb_attached"]
    assert events.count("usb_detached") == 2 and events.count("usb_attached") == 2
    truncated = query(db, "SELECT raw FROM raw_lines WHERE reject_reason = 'truncated_line'")
    assert [bytes(r["raw"]) for r in truncated] == [b'{"type":"sample","seq":2,"upt']


@pytest.mark.parametrize("name", sorted(p.name for p in SCENARIOS.glob("*.scenario")))
def test_shipped_scenarios_parse_and_replay_cleanly(tmp_path: Path, name: str):
    text = (SCENARIOS / name).read_text(encoding="utf-8")
    # An unplug must last long enough for the collector's retry loop to see it.
    db = run_scenario(tmp_path, text, speed=10.0 if "@unplug" in text else 2000.0)

    assert query(db, "SELECT COUNT(*) AS n FROM samples")[0]["n"] > 0
