"""The desired configuration the cloud hands to this Pi, and what the Pi does with it
(docs/track-a/system-design.md, "在線狀態與期望配置").

A version is applied only when it differs from the one this Pi runs, and only if it is valid: an invalid one
is refused, the old settings stay in force, and the refusal is reported in every heartbeat until another
version is applied. What is applied survives a restart (table `edge_config`), because the uplink and heartbeat
processes read it from there rather than being told.

Settings the cloud may add later are ignored here, not refused: an older Pi must keep working when the cloud
learns something new. The three it knows are all required in every version.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime

from .clock import format_utc
from .config import REPORTING_PERIOD_BOUNDS
from .store import Store

# (minimum, maximum), inclusive. The cloud validates the same bounds before a version can be assigned; the Pi
# checks again because the answer crosses a network.
SETTING_BOUNDS: Mapping[str, tuple[int, int]] = {
    "batch_period_s": REPORTING_PERIOD_BOUNDS,
    "heartbeat_period_s": REPORTING_PERIOD_BOUNDS,
    "backfill_records_per_min": (1, 100_000),
}
# Used until the first version is applied, and when the environment gives nothing else.
DEFAULT_BACKFILL_RECORDS_PER_MIN = 600
HEARTBEAT_TEXT_LIMIT = 128
# A wake-up closer than this to the boundary it aimed for waits for the next boundary instead.
_MIN_DELAY_S = 1.0


@dataclass(frozen=True)
class Applied:
    config_version: str | None
    settings: Mapping[str, int] | None
    phase_s: int | None
    error_version: str | None
    error_reason: str | None

    def batch_period_s(self, default: float) -> float:
        return float(self.settings["batch_period_s"]) if self.settings else default

    def heartbeat_period_s(self, default: float) -> float:
        return float(self.settings["heartbeat_period_s"]) if self.settings else default

    def backfill_records_per_min(self) -> int:
        return self.settings["backfill_records_per_min"] if self.settings else DEFAULT_BACKFILL_RECORDS_PER_MIN


def validate(settings: object) -> dict[str, int]:
    """The settings this Pi acts on, or ValueError saying what is wrong."""
    if not isinstance(settings, dict):
        raise ValueError("the settings must be an object")
    checked: dict[str, int] = {}
    for name, (low, high) in SETTING_BOUNDS.items():
        if name not in settings:
            raise ValueError(f"{name} is missing")
        value = settings[name]
        if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
            raise ValueError(f"{name} must be an integer from {low} to {high}, got {value!r}")
        checked[name] = value
    return checked


def read(conn: sqlite3.Connection) -> Applied:
    row = conn.execute(
        "SELECT config_version, settings, phase_s, error_version, error_reason FROM edge_config WHERE id = 1"
    ).fetchone()
    settings = json.loads(row["settings"]) if row["settings"] else None
    return Applied(row["config_version"], settings, row["phase_s"], row["error_version"], row["error_reason"])


def consider(store: Store, version: str, settings: object, phase_s: int | None, now: datetime) -> bool:
    """Apply `version` if it is new and valid; refuse it, keeping the old settings, if it is not.

    Returns True when `version` is the one now in force."""
    with store.transaction():
        if phase_s is not None:
            store.conn.execute("UPDATE edge_config SET phase_s = ? WHERE id = 1 AND phase_s IS NOT ?", (phase_s, phase_s))
        current = read(store.conn)
        valid_version = 1 <= len(version) <= HEARTBEAT_TEXT_LIMIT
        if valid_version and current.config_version == version:
            return True
        try:
            if not valid_version:
                raise ValueError(f"config_version must have 1 to {HEARTBEAT_TEXT_LIMIT} characters")
            checked = validate(settings)
        except ValueError as error:
            store.conn.execute(
                "UPDATE edge_config SET error_version = ?, error_reason = ? WHERE id = 1",
                (version[:HEARTBEAT_TEXT_LIMIT] or "<empty>", str(error)[:HEARTBEAT_TEXT_LIMIT]),
            )
            return False
        store.conn.execute(
            "UPDATE edge_config SET config_version = ?, settings = ?, applied_at = ?, error_version = NULL,"
            " error_reason = NULL WHERE id = 1",
            (version, json.dumps(checked, sort_keys=True), format_utc(now)),
        )
        return True


def next_delay(period_s: float, phase_s: int | None, now: datetime, synced: bool) -> float:
    """Seconds to wait for the next run, aimed at `phase_s` seconds into the next period of the wall clock.

    The phase is what spreads a fleet that restarted together over the period. Without a trusted clock there is
    no boundary to aim at, so the wait is one period."""
    if not synced or phase_s is None:
        return period_s
    delay = (phase_s % period_s - now.timestamp()) % period_s
    return delay if delay >= _MIN_DELAY_S else delay + period_s
