"""Time sources: UTC wall clock, monotonic clock, and whether the wall clock is trusted.

The Pi 4 has no RTC. After an offline boot the wall clock can sit at the
last shutdown time, so a timestamp is only stored when the clock is known
to be NTP-synchronised. Otherwise rows carry the monotonic reading and the
boot id, which order and space them without claiming a date.
"""

from __future__ import annotations

import logging
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

log = logging.getLogger(__name__)

_NTP_CHECK_INTERVAL_S = 30.0
_LINUX_BOOT_ID = Path("/proc/sys/kernel/random/boot_id")


class Clock(Protocol):
    boot_id: str

    def now(self) -> datetime: ...

    def mono_ms(self) -> int: ...

    def synced(self) -> bool: ...


def format_utc(moment: datetime) -> str:
    """Fixed-width UTC text (millisecond precision) that sorts as a string."""
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def parse_utc(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)


def read_boot_id() -> str:
    """Identify the current OS boot, so monotonic readings are only compared within one boot."""
    try:
        return _LINUX_BOOT_ID.read_text().strip()
    except OSError:
        pass
    try:  # macOS development machines
        out = subprocess.run(
            ["sysctl", "-n", "kern.boottime"], capture_output=True, text=True, timeout=5, check=True
        )
        return out.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return "unknown-boot"


class SystemClock:
    def __init__(self, mode: str = "timedatectl") -> None:
        self._mode = mode
        self.boot_id = read_boot_id()
        self._checked_at = float("-inf")
        self._synced = False

    def now(self) -> datetime:
        return datetime.now(UTC)

    def mono_ms(self) -> int:
        return int(time.monotonic() * 1000)

    def synced(self) -> bool:
        if self._mode == "synced":
            return True
        if self._mode == "unsynced":
            return False
        if time.monotonic() - self._checked_at >= _NTP_CHECK_INTERVAL_S:
            self._synced = _ntp_synchronized()
            self._checked_at = time.monotonic()
        return self._synced


def _ntp_synchronized() -> bool:
    try:
        out = subprocess.run(
            ["timedatectl", "show", "-p", "NTPSynchronized", "--value"],
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        # Unknown is treated as unsynced: never claim a time we cannot vouch for.
        log.warning("cannot read NTP state, treating the clock as unsynchronised: %s", exc)
        return False
    return out.stdout.strip() == "yes"
