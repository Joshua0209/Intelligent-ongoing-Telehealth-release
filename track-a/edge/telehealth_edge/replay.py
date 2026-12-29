"""Plays a scenario file through a pseudo-terminal that behaves like the UNO's USB serial port.

Stands in for the UNO when neither hardware nor a Wokwi token is at hand.
The collector opens the printed link path exactly as it would open
`/dev/serial/by-id/...`, so no simulation branch exists in the collector.

Scenario file, one step per line:

    # comment
    {"type":"boot",...}      any other line is sent as a serial line
    @sleep SECONDS           wait (scaled by --speed)
    @partial TEXT            send TEXT with no line ending
    @unplug                  remove the port: the link disappears, readers get an error
    @plug                    bring a new port back under the same link path

After every sent line the player waits one sampling interval, taken from
the latest `boot` line (so the scenario keeps its own cadence). A newly plugged
port stays silent for --plug-delay seconds, like a UNO in its bootloader.
"""

from __future__ import annotations

import errno
import fcntl
import os
import pty
import struct
import sys
import termios
import time
import tty
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .protocol import Boot, parse_line

DEFAULT_INTERVAL_MS = 1000
PLUG_DELAY_S = 2.0
READ_GRACE_S = 2.0


@dataclass(frozen=True)
class Step:
    kind: str  # "line" | "partial" | "sleep" | "unplug" | "plug"
    text: str = ""
    seconds: float = 0.0


def parse_scenario(text: str) -> list[Step]:
    steps: list[Step] = []
    for number, line in enumerate(text.splitlines(), start=1):
        if not line.strip() or line.startswith("#"):
            continue
        if not line.startswith("@"):
            steps.append(Step("line", line))
            continue
        directive, _, argument = line[1:].partition(" ")
        if directive == "sleep":
            try:
                steps.append(Step("sleep", seconds=float(argument)))
            except ValueError:
                raise ValueError(f"line {number}: @sleep needs a number of seconds") from None
        elif directive == "partial":
            steps.append(Step("partial", argument))
        elif directive in ("unplug", "plug"):
            steps.append(Step(directive))
        else:
            raise ValueError(f"line {number}: unknown directive @{directive}")
    return steps


class VirtualPort:
    """A pty whose slave side is reachable through a stable symlink, like a by-id node."""

    def __init__(self, link: Path) -> None:
        self.link = link
        self._master: int | None = None
        self._slave: int | None = None

    @property
    def plugged(self) -> bool:
        return self._master is not None

    def plug(self) -> bool:
        """Returns True when a new port appeared, False when one was already plugged in."""
        if self.plugged:
            return False
        master, slave = pty.openpty()
        tty.setraw(slave)
        os.set_blocking(master, False)
        pending = self.link.with_name(self.link.name + ".new")
        pending.unlink(missing_ok=True)
        pending.symlink_to(os.ttyname(slave))
        os.replace(pending, self.link)  # atomic: readers never see a half-made link
        # Keep our own slave descriptor open so writes never fail while no reader is attached.
        self._master, self._slave = master, slave
        return True

    def unplug(self) -> None:
        self._wait_until_read()
        self.link.unlink(missing_ok=True)
        for fd in (self._master, self._slave):
            if fd is not None:
                os.close(fd)
        self._master = self._slave = None

    def _wait_until_read(self) -> None:
        """Closing the master hangs the slave up, and Linux then drops whatever the reader has not
        read yet. A real UNO's bytes are already in the host's buffer by the time it is unplugged,
        so give the reader a moment to take what was sent. Nobody reading? Stop waiting after
        READ_GRACE_S."""
        if self._slave is None:
            return
        deadline = time.monotonic() + READ_GRACE_S
        while time.monotonic() < deadline:
            unread = struct.unpack("i", fcntl.ioctl(self._slave, termios.FIONREAD, bytes(4)))[0]
            if unread == 0:
                return
            time.sleep(0.005)

    def send(self, data: bytes) -> None:
        if self._master is None:
            return
        try:
            os.write(self._master, data)
        except BlockingIOError:
            pass  # nobody is reading and the buffer is full; a UNO would not wait either
        except OSError as exc:
            if exc.errno != errno.EIO:
                raise


def play(
    steps: list[Step],
    port: VirtualPort,
    *,
    speed: float = 1.0,
    default_interval_ms: int = DEFAULT_INTERVAL_MS,
    plug_delay_s: float = PLUG_DELAY_S,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    interval_s = default_interval_ms / 1000

    def plug() -> None:
        # A UNO that has just been plugged in sits in its bootloader for a moment before the
        # sketch prints anything. Lines sent before a reader opens the port are lost anyway,
        # because opening a serial port discards the input buffer.
        if port.plug():
            sleep(plug_delay_s / speed)

    plug()
    try:
        for step in steps:
            if step.kind == "sleep":
                sleep(step.seconds / speed)
            elif step.kind == "unplug":
                port.unplug()
            elif step.kind == "plug":
                plug()
            elif step.kind == "partial":
                port.send(step.text.encode())
            else:
                port.send(step.text.encode() + b"\n")
                interval_s = _interval_after(step.text, interval_s)
                sleep(interval_s / speed)
    finally:
        port.unplug()


def _interval_after(line: str, current_s: float) -> float:
    parsed = parse_line(line.encode())
    return parsed.interval_ms / 1000 if isinstance(parsed, Boot) else current_s


def run(scenario: Path, link: Path, *, speed: float, loop: bool, interval_ms: int, plug_delay_s: float) -> None:
    steps = parse_scenario(scenario.read_text(encoding="utf-8"))
    print(f"virtual UNO port: {link}", file=sys.stderr)
    print(f"  collect with:   telehealth-edge collect --port {link}", file=sys.stderr)
    while True:
        play(
            steps,
            VirtualPort(link),
            speed=speed,
            default_interval_ms=interval_ms,
            plug_delay_s=plug_delay_s,
        )
        if not loop:
            return
