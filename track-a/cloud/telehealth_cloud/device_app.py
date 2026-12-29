"""HTTP surface of the Device API: `POST /v1/heartbeat` (cloud-design.md section 8).

Who is calling comes from the certificate the TLS terminator verified (identity.py, authz.py), as for ingest.
This service opens the control store only: heartbeats, configuration and revocation keep working while the
telemetry store is saturated or down. It has its own concurrency limit and connection pool, so telemetry load
cannot take heartbeat capacity (a separate process in a separate target group behind the terminator).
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

from telehealth_cloud import heartbeat
from telehealth_cloud.authz import Authorizer, Grant
from telehealth_cloud.batch import Rejection
from telehealth_cloud.config import Settings
from telehealth_cloud.db import open_pool
from telehealth_cloud.identity import client_certificate
from telehealth_cloud.store import Clock

log = logging.getLogger("telehealth_cloud.device")

_UNAVAILABLE = (
    PoolTimeout,
    psycopg.OperationalError,
    psycopg.InterfaceError,
    psycopg.errors.SerializationFailure,
    psycopg.errors.DeadlockDetected,
)


def _utcnow() -> datetime:
    return datetime.now(UTC)


def create_device_app(settings: Settings | None = None, clock: Clock = _utcnow) -> FastAPI:
    settings = settings or Settings.from_env()
    inflight = threading.BoundedSemaphore(settings.max_inflight)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        pool = open_pool(settings.control_database_url, settings)
        app.state.pool = pool
        app.state.authorizer = Authorizer(pool, settings)
        try:
            yield
        finally:
            pool.close()

    app = FastAPI(title="Track A device API", lifespan=lifespan)

    def retry_later(status: int, reason: str) -> JSONResponse:
        return JSONResponse(
            {"status": "unavailable", "reason": reason},
            status_code=status,
            headers={"Retry-After": str(settings.retry_after_s)},
        )

    @app.post("/v1/heartbeat")
    async def post_heartbeat(request: Request) -> JSONResponse:
        if not inflight.acquire(blocking=False):
            return retry_later(429, "overloaded")
        try:
            identity = client_certificate(request.headers)
            grant = await run_in_threadpool(request.app.state.authorizer.grant_for, identity, clock())
            body = await _read_body(request)
            answer = await run_in_threadpool(_answer, request.app.state.pool, grant, body, clock)
            return JSONResponse(answer)
        except Rejection as rejection:
            log.info("rejected %s %s: %s", rejection.status, rejection.reason, rejection.detail)
            return JSONResponse(
                {"status": "rejected", "reason": rejection.reason, "detail": rejection.detail}, status_code=rejection.status
            )
        except _UNAVAILABLE as error:
            log.warning("control store unavailable: %s", error)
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


def _answer(pool: ConnectionPool, grant: Grant, body: bytes, clock: Clock) -> dict[str, object]:
    now = clock()
    return heartbeat.record(pool, grant, heartbeat.parse_snapshot(body), now)


def _ping(pool: ConnectionPool) -> None:
    with pool.connection() as conn:
        conn.execute("SELECT 1")


async def _read_body(request: Request) -> bytes:
    declared = request.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > heartbeat.MAX_BODY_BYTES:
        raise Rejection(413, "payload_too_large", f"body exceeds {heartbeat.MAX_BODY_BYTES} bytes")
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > heartbeat.MAX_BODY_BYTES:
            raise Rejection(413, "payload_too_large", f"body exceeds {heartbeat.MAX_BODY_BYTES} bytes")
        chunks.append(chunk)
    return b"".join(chunks)
