from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from telehealth_edge.config import Settings
from telehealth_edge.ingest import Ingestor
from telehealth_edge.store import Store


class FakeClock:
    """Deterministic clock; `advance` moves wall and monotonic time together."""

    def __init__(self, *, synced: bool = True) -> None:
        self.boot_id = "boot-A"
        self._now = datetime(2026, 12, 8, 12, 0, 0, tzinfo=UTC)
        self._mono_ms = 1_000_000
        self._synced = synced

    def now(self) -> datetime:
        return self._now

    def mono_ms(self) -> int:
        return self._mono_ms

    def synced(self) -> bool:
        return self._synced

    def advance(self, seconds: float) -> None:
        self._now += timedelta(seconds=seconds)
        self._mono_ms += int(seconds * 1000)

    def step_wall(self, seconds: float) -> None:
        """Move only the wall clock, as an NTP step would."""
        self._now += timedelta(seconds=seconds)

    def set_synced(self, synced: bool) -> None:
        self._synced = synced

    def reboot(self, boot_id: str) -> None:
        """New OS boot: the monotonic clock restarts and the wall clock is not trusted yet."""
        self.boot_id = boot_id
        self._mono_ms = 3_000
        self._synced = False


def boot_line(interval_ms: int = 5000, firmware: str = "0.5.1", sensors: str = "dht22-ldr-gp2y-mq7-max4466-r5") -> bytes:
    return json.dumps(
        {"type": "boot", "firmware_version": firmware, "sensor_revision": sensors, "interval_ms": interval_ms}
    ).encode()


def sample_line(
    seq: int,
    *,
    temp: float | None = 28.0,
    rh: float | None = 65.0,
    light: int | None = 512,
    dust: int | None = 312,
    co: int | None = 300,
    sound: int | None = 12,
    legacy: bool = False,
    legacy_v4: bool = False,
) -> bytes:
    """A v2 sample line. `legacy=True` is what firmware before 0.4.0 sent (no dust_raw, co_raw or sound_raw key);
    `legacy_v4=True` is firmware 0.4.0 (no sound_raw key)."""
    line = {
        "type": "sample",
        "seq": seq,
        "uptime_ms": (seq + 1) * 5000,
        "temp_c": temp,
        "rh_pct": rh,
        "light_raw": light,
    }
    if not legacy:
        line["dust_raw"] = dust
        line["co_raw"] = co
        if not legacy_v4:
            line["sound_raw"] = sound
    return json.dumps(line).encode()


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(db_path=tmp_path / "telehealth.db", device_id="uno-test", origin="simulation")


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def store(settings: Settings):
    opened = Store.open(settings.db_path)
    yield opened
    opened.close()


@pytest.fixture
def ingestor(store: Store, settings: Settings, clock: FakeClock) -> Ingestor:
    ing = Ingestor(store, settings, clock, port="/dev/test-port")
    ing.start()
    ing.usb_attached()
    return ing


def rows(store: Store, sql: str, *args: object) -> list[dict]:
    return [dict(row) for row in store.conn.execute(sql, args)]
