"""HTTP surface of the Query API (cloud-design.md section 6): read-only, one tenant per bearer token.

    GET /api/metrics                          the metric catalog
    GET /api/overview                         deployments, UNOs with latest readings, Pis with presence (ETag)
    GET /api/devices/{id}/timeline            raw points, or buckets when the window would not fit the point budget
    GET /api/devices/{id}/samples             raw samples, newest first, keyset paging
    GET /api/devices/{id}/events              device events, newest first, keyset paging
    GET /healthz                              both stores reachable; no token

The token is the only credential: this service sits behind a TLS terminator that does not ask for a client
certificate. It reads the control store (tokens, registry, presence) and the telemetry store, and keeps no
copy of either, so a revoked token is refused on its next request. Browsers use Grafana instead, which reads the
stores through the read-only `telehealth_reader` role.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

import psycopg
from fastapi import FastAPI, Path, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from psycopg_pool import ConnectionPool, PoolTimeout

from telehealth_cloud import query
from telehealth_cloud.admission import Admission, Throttled, bearer_token, client_source
from telehealth_cloud.batch import Rejection
from telehealth_cloud.config import Settings
from telehealth_cloud.db import open_pool
from telehealth_cloud.store import Clock

log = logging.getLogger("telehealth_cloud.query")

_UNAVAILABLE = (
    PoolTimeout,
    psycopg.OperationalError,
    psycopg.InterfaceError,
    psycopg.errors.SerializationFailure,
    psycopg.errors.DeadlockDetected,
)

# The alphabet of the ids the ingest service accepts, so nothing else can name a device or deployment.
ID_PATTERN = query.ID_PATTERN
NO_STORE = "no-store"

DeviceId = Annotated[str, Path(pattern=ID_PATTERN)]
DeploymentId = Annotated[str, Query(pattern=ID_PATTERN)]
TimeBasis = Literal["edge_received", "cloud_received"]
PageSize = Annotated[int, Query(ge=1, le=query.MAX_PAGE)]
CursorText = Annotated[str | None, Query(max_length=1024)]


def _utcnow() -> datetime:
    return datetime.now(UTC)


def create_query_app(
    settings: Settings | None = None, clock: Clock = _utcnow, monotonic: Callable[[], float] = time.monotonic
) -> FastAPI:
    """`clock` stamps the data (windows, presence); `monotonic` times the failed-authentication windows."""
    settings = settings or Settings.from_env()
    admission = Admission(settings, monotonic)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        # Nothing here writes: a statement that tried to would fail, whatever a future bug builds.
        app.state.telemetry = open_pool(settings.database_url, settings, read_only=True)
        app.state.control = open_pool(settings.control_database_url, settings, read_only=True)
        try:
            yield
        finally:
            app.state.telemetry.close()
            app.state.control.close()

    app = FastAPI(title="Track A query API", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)

    def retry_later(status: int, reason: str, retry_after_s: int | None = None) -> JSONResponse:
        wait = settings.retry_after_s if retry_after_s is None else retry_after_s
        return JSONResponse(
            {"status": "unavailable", "reason": reason},
            status_code=status,
            headers={"Retry-After": str(wait), "Cache-Control": NO_STORE},
        )

    def refusal(rejection: Rejection) -> JSONResponse:
        headers = {"Cache-Control": NO_STORE}
        if rejection.status == 401:
            headers["WWW-Authenticate"] = "Bearer"
        return JSONResponse(
            {"status": "rejected", "reason": rejection.reason, "detail": rejection.detail},
            status_code=rejection.status,
            headers=headers,
        )

    @app.exception_handler(RequestValidationError)
    async def invalid_parameter(_: Request, error: RequestValidationError) -> JSONResponse:
        detail = "; ".join(
            f"{'.'.join(str(part) for part in problem['loc'][1:])}: {problem['msg']}" for problem in error.errors()
        )
        return refusal(Rejection(422, "invalid_parameter", detail))

    async def authenticate(request: Request) -> str:
        """The tenant of the request's token. Cheap refusals come first and touch neither a pool nor the database."""
        peer = request.client.host if request.client else None
        source = client_source(request.headers.getlist("x-forwarded-for"), peer, settings.trusted_proxy_hops)
        admission.check_source(source)
        try:
            token = bearer_token(request.headers.get("authorization"))
        except Rejection:
            admission.record_failure(source)
            raise
        with admission.verifying():
            tenant_id = await run_in_threadpool(query.tenant_for_token, request.app.state.control, token, clock())
        if tenant_id is None:
            admission.record_failure(source)
            raise Rejection(401, "token_invalid", "the token is unknown, expired or revoked")
        return tenant_id

    async def answer(request: Request, work: Callable[[str], dict[str, Any] | Response]) -> Response:
        """Authentication, then admission of the tenant, then `work(tenant_id)` on a worker thread."""
        try:
            tenant_id = await authenticate(request)
            with admission.working(tenant_id):
                result = await run_in_threadpool(work, tenant_id)
                response = JSONResponse(result) if isinstance(result, dict) else result
                response.headers.setdefault("Cache-Control", NO_STORE)
                return response
        except Throttled as throttled:
            return retry_later(429, throttled.reason, throttled.retry_after_s)
        except Rejection as rejection:
            log.info("rejected %s %s: %s", rejection.status, rejection.reason, rejection.detail)
            return refusal(rejection)
        except psycopg.errors.QueryCanceled:  # an OperationalError, so it must come first
            log.warning("query cut off after %d ms", query.STATEMENT_TIMEOUT_MS)
            return retry_later(503, "query_timeout")
        except _UNAVAILABLE as error:
            log.warning("store unavailable: %s", error)
            return retry_later(503, "database_unavailable")

    @app.get("/healthz")
    async def healthz(request: Request) -> JSONResponse:
        try:
            await run_in_threadpool(_ping, request.app.state.telemetry, request.app.state.control)
        except _UNAVAILABLE:
            return retry_later(503, "database_unavailable")
        return JSONResponse({"status": "ok"})

    @app.get("/api/metrics")
    async def metrics(request: Request) -> Response:
        return await answer(request, lambda _tenant: {"metrics": query.metric_catalog(request.app.state.telemetry)})

    @app.get("/api/overview")
    async def overview(request: Request) -> Response:
        def work(tenant_id: str) -> Response:
            document = query.overview(request.app.state.telemetry, request.app.state.control, tenant_id, clock())
            body = json.dumps(document, sort_keys=True, separators=(",", ":")).encode()
            etag = '"' + hashlib.sha256(body).hexdigest()[:32] + '"'
            headers = {"ETag": etag, "Cache-Control": "no-cache"}
            if _etag_matches(request.headers.get("if-none-match"), etag):
                return Response(status_code=304, headers=headers)
            return Response(body, media_type="application/json", headers=headers)

        return await answer(request, work)

    @app.get("/api/devices/{device_id}/timeline")
    async def device_timeline(
        request: Request,
        device_id: DeviceId,
        deployment_id: DeploymentId,
        time_basis: TimeBasis = query.DEFAULT_TIME_BASIS,
        from_: Annotated[str | None, Query(alias="from", max_length=64)] = None,
        to: Annotated[str | None, Query(max_length=64)] = None,
        metrics: Annotated[str | None, Query(max_length=512)] = None,
        max_points: Annotated[int, Query(ge=query.MIN_POINTS_PER_SERIES, le=query.MAX_POINTS_PER_SERIES)] = query.MAX_POINTS_PER_SERIES,
    ) -> Response:
        def work(tenant_id: str) -> dict[str, Any]:
            window = query.Window.resolve(from_, to, clock)
            query.authorize(request.app.state.control, tenant_id, device_id, deployment_id)
            return query.timeline(
                request.app.state.telemetry, device_id=device_id, deployment_id=deployment_id, time_basis=time_basis,
                window=window, metrics_text=metrics, max_points=max_points,
            )

        return await answer(request, work)

    @app.get("/api/devices/{device_id}/samples")
    async def device_samples(
        request: Request,
        device_id: DeviceId,
        deployment_id: DeploymentId,
        time_basis: TimeBasis | None = None,
        from_: Annotated[str | None, Query(alias="from", max_length=64)] = None,
        to: Annotated[str | None, Query(max_length=64)] = None,
        limit: PageSize = query.DEFAULT_PAGE,
        cursor: CursorText = None,
    ) -> Response:
        def work(tenant_id: str) -> dict[str, Any]:
            query.authorize(request.app.state.control, tenant_id, device_id, deployment_id)
            return query.samples(
                request.app.state.telemetry, device_id=device_id, deployment_id=deployment_id, time_basis=time_basis,
                start_text=from_, end_text=to, limit=limit, cursor=cursor, clock=clock,
            )

        return await answer(request, work)

    @app.get("/api/devices/{device_id}/events")
    async def device_events(
        request: Request,
        device_id: DeviceId,
        deployment_id: DeploymentId,
        from_: Annotated[str | None, Query(alias="from", max_length=64)] = None,
        to: Annotated[str | None, Query(max_length=64)] = None,
        limit: PageSize = query.DEFAULT_PAGE,
        cursor: CursorText = None,
    ) -> Response:
        def work(tenant_id: str) -> dict[str, Any]:
            query.authorize(request.app.state.control, tenant_id, device_id, deployment_id)
            return query.events(
                request.app.state.telemetry, device_id=device_id, deployment_id=deployment_id, start_text=from_,
                end_text=to, limit=limit, cursor=cursor, clock=clock,
            )

        return await answer(request, work)

    return app


def _etag_matches(header: str | None, etag: str) -> bool:
    if header is None:
        return False
    return header.strip() == "*" or any(candidate.strip().removeprefix("W/") == etag for candidate in header.split(","))


def _ping(telemetry: ConnectionPool, control: ConnectionPool) -> None:
    for pool in (telemetry, control):
        with pool.connection() as conn:
            conn.execute("SELECT 1")
