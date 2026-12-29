"""HTTP surface of the ingest service: POST /v1/telemetry/batches.

The response is the receipt (system-design.md, "交付確認與失敗"). 200 is sent only after the database
transaction committed; a process that dies before or after that point leaves the Pi to resend the same
bytes, and the receipt for them is the same either way.

Who is calling is not in the body: the TLS terminator in front of this service verifies the client
certificate and forwards its serial and subject (identity.py). The registry decides what that reporter may
send (authz.py): 401 without a forwarded certificate, 403 for an unknown, expired or disabled one and for a
device, deployment or record time outside its assignments, 503 when the control store cannot answer and the
cached answer is gone. The service must be reachable only through the terminator, which overwrites the headers.

Heartbeats are not served here: the Device API is its own service (device_app.py), with its own capacity.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import psycopg
from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from psycopg_pool import ConnectionPool, PoolTimeout

from telehealth_cloud.authz import Authorizer, Grant
from telehealth_cloud.batch import MAX_COMPRESSED_BYTES, Rejection, parse_batch
from telehealth_cloud.config import Settings
from telehealth_cloud.db import open_pool
from telehealth_cloud.identity import client_certificate
from telehealth_cloud.store import Clock, Receipt, Store

log = logging.getLogger("telehealth_cloud.ingest")

# Transient: the transaction rolled back, and sending the same bytes again can succeed.
_UNAVAILABLE = (
    PoolTimeout,
    psycopg.OperationalError,
    psycopg.InterfaceError,
    psycopg.errors.SerializationFailure,
    psycopg.errors.DeadlockDetected,
)


def _utcnow() -> datetime:
    return datetime.now(UTC)


def create_app(settings: Settings | None = None, clock: Clock = _utcnow) -> FastAPI:
    settings = settings or Settings.from_env()
    inflight = threading.BoundedSemaphore(settings.max_inflight)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        pool = open_pool(settings.database_url, settings)
        control = open_pool(settings.control_database_url, settings)
        app.state.pool = pool
        app.state.store = Store(pool, clock)
        app.state.authorizer = Authorizer(control, settings)
        try:
            yield
        finally:
            control.close()
            pool.close()

    app = FastAPI(title="Track A ingest", lifespan=lifespan)

    def retry_later(status: int, reason: str) -> JSONResponse:
        return JSONResponse(
            {"status": "unavailable", "reason": reason},
            status_code=status,
            headers={"Retry-After": str(settings.retry_after_s)},
        )

    def refuse(rejection: Rejection) -> JSONResponse:
        state = "conflict" if rejection.status == 409 else "rejected"
        return JSONResponse(
            {"status": state, "reason": rejection.reason, "detail": rejection.detail}, status_code=rejection.status
        )

    @app.post("/v1/telemetry/batches")
    async def post_batch(request: Request) -> JSONResponse:
        if not inflight.acquire(blocking=False):
            return retry_later(429, "overloaded")
        try:
            identity = client_certificate(request.headers)
            grant = await run_in_threadpool(request.app.state.authorizer.grant_for, identity, clock())
            body = await _read_body(request)
            receipt = await run_in_threadpool(
                _accept, request.app.state.store, grant, body, request.headers.get("content-encoding"), clock
            )
            return JSONResponse(receipt.to_json())
        except Rejection as rejection:
            log.info("rejected %s %s: %s", rejection.status, rejection.reason, rejection.detail)
            return refuse(rejection)
        except _UNAVAILABLE as error:
            log.warning("database unavailable: %s", error)
            return retry_later(503, "database_unavailable")
        finally:
            inflight.release()

    @app.get("/healthz")
    async def healthz(request: Request) -> JSONResponse:
        try:
            await run_in_threadpool(_ping, request.app.state.pool)
        except _UNAVAILABLE:
            return retry_later(503, "database_unavailable")
        return JSONResponse({"status": "ok"})

    return app


def _accept(store: Store, grant: Grant, body: bytes, content_encoding: str | None, clock: Clock) -> Receipt:
    now = clock()
    batch = parse_batch(body, content_encoding, now)
    grant.authorize_batch(batch, now)
    return store.accept(batch)


def _ping(pool: ConnectionPool) -> None:
    with pool.connection() as conn:
        conn.execute("SELECT 1")


async def _read_body(request: Request) -> bytes:
    declared = request.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > MAX_COMPRESSED_BYTES:
        raise Rejection(413, "payload_too_large", f"body exceeds {MAX_COMPRESSED_BYTES} bytes")
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_COMPRESSED_BYTES:
            raise Rejection(413, "payload_too_large", f"body exceeds {MAX_COMPRESSED_BYTES} bytes")
        chunks.append(chunk)
    return b"".join(chunks)
