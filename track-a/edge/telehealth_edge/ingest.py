"""Turns serial lines and connection changes into committed rows.

No serial I/O lives here, so every rule can be tested with plain bytes.

Rules (docs/track-a/spec.md, "USB 序列協定 v2"):
- Every line is stored raw, with its receipt, before it is judged.
- A `boot` line always opens a new stream. A `sample` opens one when the
  connection has no stream yet (`port_open`) or its `seq` did not advance
  without a boot line (`seq_rollback`, flagged as uncertain).
- A sample is identified by `(device_id, stream_id, seq)`; an old row is
  never overwritten.
- In-memory state moves only after the transaction commits, so a failed
  write is neither counted as saved nor allowed to skew later decisions.
"""

from __future__ import annotations

import logging
import os
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, replace

from .clock import Clock, format_utc
from .config import Settings
from .protocol import Boot, Rejected, config_version, parse_line
from .store import Receipt, Store

log = logging.getLogger(__name__)

SYNCED = "synced"
UNSYNCED = "unsynced"

_Effects = list[Callable[[], None]]


@dataclass(frozen=True)
class StreamState:
    stream_id: str
    last_seq: int | None
    firmware_version: str | None
    sensor_revision: str | None
    interval_ms: int | None
    config_version: str | None


class Ingestor:
    def __init__(self, store: Store, settings: Settings, clock: Clock, port: str) -> None:
        self.store = store
        self.settings = settings
        self.clock = clock
        self.port = port
        self.write_errors = 0
        self._stream: StreamState | None = None
        self._usb = "detached"
        self._running = False
        self._clock_synced: bool | None = None
        self._last_heartbeat_ms: int | None = None

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> bool:
        previous = self.store.last_lifecycle_event(self.settings.device_id)
        # A run that ended without collector_stop was killed or lost power.
        previous_run = {None: "none", "collector_stop": "clean"}.get(previous, "unclean")
        self._running = True

        def work(receipt: Receipt, effects: _Effects) -> None:
            self._event(
                "collector_start",
                None,
                receipt,
                {"pid": os.getpid(), "port": self.port, "previous_run": previous_run},
            )
            self._upsert_state(receipt)

        return self._write(work)

    def stop(self) -> bool:
        self._running = False

        def work(receipt: Receipt, effects: _Effects) -> None:
            self._event("collector_stop", None, receipt, {"pid": os.getpid()})
            self._upsert_state(receipt, usb="unknown")

        return self._write(work)

    def usb_attached(self) -> bool:
        # What the port is doing is a fact about the process, not the database: it takes effect
        # even if the event cannot be written, so a failed write cannot attach the next
        # connection's samples to the previous connection's stream.
        self._usb = "attached"
        self._stream = None  # the next line opens a stream for this connection

        def work(receipt: Receipt, effects: _Effects) -> None:
            self._event("usb_attached", None, receipt, {"port": self.port})
            self._upsert_state(receipt)

        return self._write(work)

    def usb_detached(self, partial: bytes = b"", reason: str = "") -> bool:
        """Record the loss of the connection and any half line that was in flight."""
        stream_id = self._stream.stream_id if self._stream else None
        self._usb = "detached"

        def work(receipt: Receipt, effects: _Effects) -> None:
            if partial:
                self.store.insert_raw_line(
                    self.settings.device_id, stream_id, partial, "rejected", "truncated_line", receipt
                )
            self._event("usb_detached", stream_id, receipt, {"port": self.port, "reason": reason})
            self._upsert_state(receipt)

        return self._write(work)

    def heartbeat_if_due(self) -> None:
        now = self.clock.mono_ms()
        if self._last_heartbeat_ms is not None:
            if now - self._last_heartbeat_ms < self.settings.heartbeat_s * 1000:
                return
        self._last_heartbeat_ms = now
        self._write(lambda receipt, effects: self._upsert_state(receipt))

    # -- lines -------------------------------------------------------------

    def handle_line(self, raw: bytes, *, too_long: bool = False) -> bool:
        """Store one received line. Returns False when it could not be committed."""
        if not raw.strip():
            return True
        parsed = Rejected("line_too_long") if too_long else parse_line(raw)

        def work(receipt: Receipt, effects: _Effects) -> None:
            device = self.settings.device_id
            if isinstance(parsed, Rejected):
                current = self._stream.stream_id if self._stream else None
                self.store.insert_raw_line(device, current, raw, "rejected", parsed.reason, receipt)
                return

            if isinstance(parsed, Boot):
                stream = self._open_stream(receipt, "boot", boot=parsed)
                self._event("device_boot", stream.stream_id, receipt, _boot_detail(parsed))
                self.store.insert_raw_line(device, stream.stream_id, raw, "accepted", None, receipt)
                effects.append(lambda: setattr(self, "_stream", stream))
                return

            stream = self._stream
            if stream is None:
                stream = self._open_stream(receipt, "port_open")
            elif stream.last_seq is not None and parsed.seq <= stream.last_seq:
                previous = stream
                stream = self._open_stream(receipt, "seq_rollback", inherit=previous)
                self._event(
                    "seq_rollback",
                    stream.stream_id,
                    receipt,
                    {
                        "previous_stream_id": previous.stream_id,
                        "previous_last_seq": previous.last_seq,
                        "seq": parsed.seq,
                        "uncertain": True,
                    },
                )
            raw_id = self.store.insert_raw_line(device, stream.stream_id, raw, "accepted", None, receipt)
            self.store.insert_sample(
                device,
                stream.stream_id,
                parsed,
                receipt,
                firmware_version=stream.firmware_version,
                sensor_revision=stream.sensor_revision,
                config_version=stream.config_version,
                raw_line_id=raw_id,
                deployment_id=self.settings.deployment_id,
            )
            advanced = replace(stream, last_seq=parsed.seq)
            effects.append(lambda: setattr(self, "_stream", advanced))

        return self._write(work)

    # -- helpers -----------------------------------------------------------

    def _open_stream(
        self,
        receipt: Receipt,
        reason: str,
        *,
        boot: Boot | None = None,
        inherit: StreamState | None = None,
    ) -> StreamState:
        if boot is not None:
            meta = (boot.firmware_version, boot.sensor_revision, boot.interval_ms, config_version(boot.interval_ms))
        elif inherit is not None:
            # Assumed unchanged; the missing boot line is why this stream is "uncertain".
            meta = (inherit.firmware_version, inherit.sensor_revision, inherit.interval_ms, inherit.config_version)
        else:
            meta = (None, None, None, None)
        device = self.settings.device_id
        stream_id = self.store.insert_stream(
            device,
            self.store.next_stream_no(device),
            reason,
            receipt,
            firmware_version=meta[0],
            sensor_revision=meta[1],
            interval_ms=meta[2],
            config_version=meta[3],
            origin=self.settings.origin,
            port=self.port,
        )
        return StreamState(stream_id, None, *meta)

    def _event(self, event_type: str, stream_id: str | None, receipt: Receipt, detail: dict) -> None:
        self.store.insert_event(
            self.settings.device_id,
            event_type,
            stream_id,
            receipt,
            detail,
            deployment_id=self.settings.deployment_id,
        )

    def _upsert_state(self, receipt: Receipt, *, usb: str | None = None) -> None:
        self.store.upsert_state(
            self.settings.device_id,
            running=int(self._running),
            pid=os.getpid(),
            boot_id=receipt.boot_id,
            heartbeat_mono_ms=receipt.mono_ms,
            heartbeat_interval_s=self.settings.heartbeat_s,
            usb_state=self._usb if usb is None else usb,
            usb_observed_mono_ms=receipt.mono_ms,
            port=self.port,
            origin=self.settings.origin,
            write_errors=self.write_errors,
        )

    def _receipt(self) -> Receipt:
        synced = self.clock.synced()
        return Receipt(
            at=format_utc(self.clock.now()) if synced else None,
            time_quality=SYNCED if synced else UNSYNCED,
            boot_id=self.clock.boot_id,
            mono_ms=self.clock.mono_ms(),
        )

    def _write(self, work: Callable[[Receipt, _Effects], None]) -> bool:
        receipt = self._receipt()
        synced = receipt.time_quality == SYNCED
        effects: _Effects = []
        try:
            with self.store.transaction():
                previous = self._clock_synced
                if (previous is None and not synced) or (previous is not None and previous != synced):
                    self._event("clock_synced" if synced else "clock_unsynced", None, receipt, {})
                work(receipt, effects)
        except sqlite3.Error:
            self.write_errors += 1
            log.exception("write failed; nothing from this step was saved")
            return False
        self._clock_synced = synced
        for apply in effects:
            apply()
        return True


def _boot_detail(boot: Boot) -> dict:
    return {
        "firmware_version": boot.firmware_version,
        "sensor_revision": boot.sensor_revision,
        "interval_ms": boot.interval_ms,
    }
