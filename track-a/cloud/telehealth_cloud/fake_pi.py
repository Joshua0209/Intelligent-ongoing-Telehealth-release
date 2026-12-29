"""A stand-in for the Pi uploader: builds batches, freezes their bytes and delivers them as the contract says.

Only what the contract fixes is implemented here (system-design.md, "交付確認與失敗"). The real queue lives on
the Pi (track-a/edge, `telehealth-edge uplink`); this client lets the cloud side be accepted without one.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import http.client
import json
import random
import ssl
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

SCHEMA = "envhealth.batch.v1"
HEARTBEAT_SCHEMA = "envhealth.heartbeat.v1"
BATCH_PATH = "/v1/telemetry/batches"
HEARTBEAT_PATH = "/v1/heartbeat"


def utc_text(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def freeze(document: dict[str, object]) -> bytes:
    """The one serialisation of a batch. Every resend sends exactly these bytes."""
    return json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def make_sample(stream_id: str, seq: int, at: datetime | None, *, temp_c: float | None = 28.0, rh_pct: float | None = 65.0, light_raw: int = 512, dust_raw: int | None = 312, co_raw: int | None = 300, sound_raw: int | None = 42) -> dict[str, object]:
    def metric(value: float | int | None, error_code: str) -> dict[str, object]:
        if value is None:
            return {"value": None, "quality": "missing", "error_code": error_code}
        return {"value": value, "quality": "valid"}

    return {
        "kind": "sample",
        "stream_id": stream_id,
        "seq": seq,
        "uptime_ms": 5000 * (seq + 1),
        "edge_received_at": utc_text(at) if at else None,
        "firmware_version": "0.5.1",
        "sensor_revision": "dht22-ldr-gp2y-mq7-max4466-r5",
        "config_version": "sample-5s-v1",
        "metrics": {
            "temp_c": metric(temp_c, "SENSOR_TIMEOUT"),
            "rh_pct": metric(rh_pct, "SENSOR_TIMEOUT"),
            "light_raw": metric(light_raw, "ADC_ERROR"),
            "dust_raw": metric(dust_raw, "ADC_ERROR"),
            "co_raw": metric(co_raw, "ADC_ERROR"),
            "sound_raw": metric(sound_raw, "ADC_ERROR"),
        },
    }


def make_event(event_id: str, event_type: str, stream_id: str | None, at: datetime | None) -> dict[str, object]:
    return {
        "kind": "event",
        "event_id": event_id,
        "event_type": event_type,
        "stream_id": stream_id,
        "observed_at": utc_text(at) if at else None,
        "time_quality": "synced" if at else "unsynced",
        "detail": {},
    }


def make_batch(
    device_id: str,
    deployment_id: str,
    batch_id: str,
    created_at: datetime,
    records: list[dict[str, object]],
) -> bytes:
    return freeze(
        {
            "schema": SCHEMA,
            "device_id": device_id,
            "deployment_id": deployment_id,
            "batch_id": batch_id,
            "batch_created_at": utc_text(created_at),
            "records": records,
        }
    )


def make_stream_report(stream_id: str, first_seq: int, last_seq: int, delivered: int, untimed: int = 0) -> dict[str, object]:
    return {"stream_id": stream_id, "first_seq": first_seq, "last_seq": last_seq, "delivered_count": delivered, "untimed_count": untimed}


def make_device_report(
    device_id: str,
    deployment_id: str,
    streams: list[dict[str, object]],
    *,
    link_state: str = "attached",
    observed_at: datetime | None = None,
    last_received_at: datetime | None = None,
) -> dict[str, object]:
    return {
        "device_id": device_id,
        "deployment_id": deployment_id,
        "link_state": link_state,
        "observed_at": utc_text(observed_at) if observed_at else None,
        "last_received_at": utc_text(last_received_at) if last_received_at else None,
        "firmware_version": "0.5.1",
        "sensor_revision": "dht22-ldr-gp2y-mq7-max4466-r5",
        "streams": streams,
    }


def make_heartbeat(
    sent_at: datetime,
    devices: list[dict[str, object]],
    *,
    clock_synced: bool = True,
    applied_config_version: str | None = None,
    config_error: dict[str, str] | None = None,
    pending_batches: int = 0,
    oldest_pending_at: datetime | None = None,
    backfill: list[dict[str, object]] | None = None,
) -> bytes:
    """A heartbeat request body as the Pi sends it (system-design.md, "在線狀態與期望配置")."""
    return json.dumps(
        {
            "schema": HEARTBEAT_SCHEMA,
            "sent_at": utc_text(sent_at),
            "clock_synced": clock_synced,
            "edge_version": "0.1.0",
            "applied_config_version": applied_config_version,
            "config_error": config_error,
            "certificate_not_after": None,
            "pending_batches": pending_batches,
            "oldest_pending_at": utc_text(oldest_pending_at) if oldest_pending_at else None,
            "devices": devices,
            "backfill": backfill or [],
        }
    ).encode()


@dataclass(frozen=True)
class Response:
    status: int
    body: dict[str, object]
    retry_after: float | None = None


def tls_context(identity_pem: str | None = None, ca_pem: str | None = None) -> ssl.SSLContext:
    """A client TLS context: trust `ca_pem` (default: the system roots), present `identity_pem` (key and certificate chain) if given."""
    context = ssl.create_default_context(cafile=ca_pem)
    if identity_pem:
        context.load_cert_chain(identity_pem)
    return context


def post(
    url: str,
    body: bytes,
    *,
    compress: bool = False,
    timeout: float = 10.0,
    context: ssl.SSLContext | None = None,
    headers: Mapping[str, str] | None = None,
    path: str = BATCH_PATH,
) -> Response:
    """One attempt. Connection failures, timeouts and responses cut off or unreadable mid-way propagate
    as OSError: the cloud may have committed, and only a resend of the same bytes settles that.

    `context` carries the client certificate for an https URL. `headers` are extra request headers: what the
    TLS terminator would forward, for a service reached directly in a test. `path` selects the endpoint."""
    payload = gzip.compress(body, mtime=0) if compress else body
    all_headers = {"Content-Type": "application/json", **(headers or {})}
    if compress:
        all_headers["Content-Encoding"] = "gzip"
    request = urllib.request.Request(url.rstrip("/") + path, data=payload, headers=all_headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout, context=context) as reply:
            try:
                return Response(reply.status, json.loads(reply.read()))
            except (http.client.HTTPException, ValueError) as error:
                raise ConnectionError(f"response body incomplete or unreadable: {error!r}") from error
    except urllib.error.HTTPError as error:
        retry_after = error.headers.get("Retry-After")
        try:
            parsed = json.loads(error.read() or b"{}")
        except (http.client.HTTPException, ValueError):
            parsed = {}  # the status already says what to do; the body only explains
        return Response(error.code, parsed, float(retry_after) if retry_after else None)
    except http.client.HTTPException as error:  # e.g. the status line itself was cut off
        raise ConnectionError(f"response incomplete: {error!r}") from error


class DeliveryError(Exception):
    """The batch must be quarantined or the contract was violated; resending will not help."""

    def __init__(self, message: str, response: Response | None = None) -> None:
        super().__init__(message)
        self.response = response


def deliver(
    url: str,
    body: bytes,
    *,
    compress: bool = False,
    attempts: int = 8,
    timeout: float = 10.0,
    sleep: Callable[[float], None] = time.sleep,
    jitter: Callable[[], float] = random.random,
    context: ssl.SSLContext | None = None,
    headers: Mapping[str, str] | None = None,
) -> Response:
    """Send until accepted. Retry the same bytes on 429/503, timeouts and connection failures.

    A 200 only counts when its digest matches the bytes sent; the caller may then drop the batch.
    409 and the 4xx rejections raise `DeliveryError`: the batch is quarantined, never retried.
    """
    digest = hashlib.sha256(body).hexdigest()
    for attempt in range(attempts):
        try:
            response = post(url, body, compress=compress, timeout=timeout, context=context, headers=headers)
        except OSError:
            response = None
        if response is not None:
            if response.status == 200:
                if response.body.get("status") != "accepted" or response.body.get("batch_digest") != digest:
                    raise DeliveryError("receipt does not match the bytes that were sent", response)
                return response
            if response.status not in (429, 503):
                raise DeliveryError(f"{response.status} {response.body.get('reason')}", response)
        wait = (response.retry_after if response and response.retry_after else min(2.0**attempt, 30.0))
        sleep(wait * (1.0 + jitter()))
    raise DeliveryError(f"not accepted after {attempts} attempts")


def deliver_concurrently(
    url: str, body: bytes, senders: int, *, compress: bool = False, context: ssl.SSLContext | None = None
) -> list[Response | DeliveryError]:
    """The same frozen bytes from several threads at once: what an impatient retry looks like to the cloud."""
    results: list[Response | DeliveryError] = [DeliveryError("did not finish")] * senders

    def send(slot: int) -> None:
        try:
            results[slot] = deliver(url, body, compress=compress, context=context)
        except DeliveryError as error:
            results[slot] = error

    threads = [threading.Thread(target=send, args=(slot,)) for slot in range(senders)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="telehealth-fake-pi", description=__doc__)
    parser.add_argument("--url", default="https://localhost:8443", help="the device listener (mTLS)")
    parser.add_argument("--identity", help="PEM with the client key and certificate chain (from `telehealth-edge enroll`)")
    parser.add_argument("--ca", help="PEM of the project root CA that signed the gateway's certificate")
    parser.add_argument("--device-id", default="uno-fake")
    parser.add_argument("--deployment-id", default="install-fake")
    parser.add_argument("--batches", type=int, default=3)
    parser.add_argument("--samples-per-batch", type=int, default=12)
    parser.add_argument("--gzip", action="store_true", help="send Content-Encoding: gzip")
    parser.add_argument("--concurrent-sends", type=int, default=1, help="send each batch from N threads at once")
    parser.add_argument("--run-id", default=datetime.now(UTC).strftime("%Y%m%dT%H%M%S"), help="makes batch and stream ids unique per run")
    args = parser.parse_args(argv)

    context = tls_context(args.identity, args.ca) if args.url.startswith("https") else None
    start = datetime.now(UTC) - timedelta(seconds=5 * args.batches * args.samples_per_batch)
    stream_id = f"stream-{args.run_id}"
    failures = 0
    for number in range(args.batches):
        first = number * args.samples_per_batch
        records = [
            make_sample(stream_id, seq, start + timedelta(seconds=5 * seq), temp_c=25.0 + (seq % 7) / 2)
            for seq in range(first, first + args.samples_per_batch)
        ]
        created_at = start + timedelta(seconds=5 * (first + args.samples_per_batch))
        body = make_batch(args.device_id, args.deployment_id, f"batch-{args.run_id}-{number:04d}", created_at, records)
        for result in deliver_concurrently(args.url, body, args.concurrent_sends, compress=args.gzip, context=context):
            if isinstance(result, Response):
                print(f"batch {number}: {result.status} accepted_at={result.body['accepted_at']}")
            else:
                failures += 1
                print(f"batch {number}: FAILED {result}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
