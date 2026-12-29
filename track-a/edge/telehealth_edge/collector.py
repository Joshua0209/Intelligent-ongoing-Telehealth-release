"""Reads the UNO serial stream and feeds `Ingestor`.

The same code opens a real port (`/dev/serial/by-id/...`), a Wokwi
RFC2217 server (`rfc2217://localhost:4000`) or a pty made by `replay`;
`serial.serial_for_url` picks the transport.
"""

from __future__ import annotations

import logging
import os
import threading
from collections.abc import Callable
from dataclasses import dataclass

import serial

from .clock import Clock, SystemClock
from .config import Settings
from .ingest import Ingestor
from .protocol import MAX_LINE_BYTES
from .store import Store

log = logging.getLogger(__name__)

Opener = Callable[[str, Settings], serial.SerialBase]


@dataclass(frozen=True)
class Line:
    data: bytes
    too_long: bool = False


class LineSplitter:
    """Cuts a byte stream into lines; accepts LF or CRLF and bounds memory on garbage."""

    def __init__(self, max_bytes: int = MAX_LINE_BYTES) -> None:
        self._max = max_bytes
        self._buf = b""
        self._discarding = False  # inside the tail of a line already reported as too long

    def feed(self, data: bytes) -> list[Line]:
        lines: list[Line] = []
        self._buf += data
        while (end := self._buf.find(b"\n")) >= 0:
            chunk, self._buf = self._buf[:end], self._buf[end + 1 :]
            if self._discarding:
                self._discarding = False
                continue
            chunk = chunk.removesuffix(b"\r")
            lines.append(Line(chunk[: self._max], too_long=len(chunk) > self._max))
        if self._discarding:
            self._buf = b""
        elif len(self._buf) > self._max:
            lines.append(Line(self._buf[: self._max], too_long=True))
            self._buf = b""
            self._discarding = True
        return lines

    def take_partial(self) -> bytes:
        """Bytes of an unfinished line, e.g. cut off by an unplug."""
        partial, self._buf = self._buf, b""
        self._discarding = False
        return partial


def open_port(port: str, settings: Settings) -> serial.SerialBase:
    return serial.serial_for_url(port, baudrate=settings.baudrate, timeout=1.0)


def run_collector(
    settings: Settings,
    stop: threading.Event,
    *,
    clock: Clock | None = None,
    opener: Opener = open_port,
    retry_s: float = 1.0,
) -> None:
    port = settings.serial_port
    if not port:
        raise ValueError("a serial port is required (--port or TELEHEALTH_SERIAL_PORT)")
    clock = clock or SystemClock(settings.clock_mode)
    store = Store.open(settings.db_path)
    ingestor = Ingestor(store, settings, clock, port)
    ingestor.start()
    open_failed = False
    try:
        while not stop.is_set():
            try:
                ser = opener(port, settings)
            except (serial.SerialException, OSError) as exc:
                if not open_failed:
                    log.warning("cannot open %s: %s (retrying)", port, exc)
                open_failed = True
                ingestor.heartbeat_if_due()
                stop.wait(retry_s)
                continue
            open_failed = False
            log.info("attached: %s", port)
            ingestor.usb_attached()
            reason, partial = _read_until_lost(ser, ingestor, stop, port)
            if stop.is_set():
                break
            log.warning("detached: %s (%s)", port, reason)
            ingestor.usb_detached(partial, reason)
            stop.wait(retry_s)
    finally:
        ingestor.stop()
        store.close()


def _read_until_lost(
    ser: serial.SerialBase, ingestor: Ingestor, stop: threading.Event, port: str
) -> tuple[str, bytes]:
    splitter = LineSplitter()
    reason = "stopped"
    try:
        while not stop.is_set():
            ingestor.heartbeat_if_due()
            chunk = ser.read(max(1, ser.in_waiting))
            if not chunk:
                # A pty or by-id node whose path was removed can read as empty forever.
                if "://" not in port and not os.path.exists(port):
                    raise serial.SerialException("port path disappeared")
                continue
            for line in splitter.feed(chunk):
                ingestor.handle_line(line.data, too_long=line.too_long)
    except (serial.SerialException, OSError) as exc:
        reason = str(exc) or type(exc).__name__
    finally:
        try:
            ser.close()
        except (serial.SerialException, OSError):
            pass
    return reason, splitter.take_partial()
