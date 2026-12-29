"""The provisioning service: pairing a Pi and renewing its certificate (cloud-design.md section 3).

- `POST /v1/provision`: claim token and CSR, over TLS without a client certificate. The one request
  that is allowed without a certificate; it is useless without an unspent claim.
- `POST /v1/certificates/renew`: a CSR, over mTLS with the certificate being replaced. Old and new
  certificates are both valid until the old one expires, so the Pi never has a gap.

The private key is generated on the Pi and only the CSR travels. The certificate's common name is the
reporter id; the CSR must already carry it, because the CA signs exactly what the token names.
"""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import psycopg
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.x509.oid import NameOID
from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from psycopg_pool import PoolTimeout

from telehealth_cloud import registry
from telehealth_cloud.authz import Authorizer
from telehealth_cloud.batch import Rejection
from telehealth_cloud.ca import CertificateSigner, IssuedCertificate, SigningError, StepCaSigner
from telehealth_cloud.config import Settings
from telehealth_cloud.db import open_pool
from telehealth_cloud.identity import client_certificate
from telehealth_cloud.store import Clock

log = logging.getLogger("telehealth_cloud.provisioning")

MAX_BODY_BYTES = 16 * 1024
MIN_RSA_BITS = 2048
_UNAVAILABLE = (
    PoolTimeout,
    psycopg.OperationalError,
    psycopg.InterfaceError,
    psycopg.errors.SerializationFailure,
    psycopg.errors.DeadlockDetected,
)


def _utcnow() -> datetime:
    return datetime.now(UTC)


def default_signer(settings: Settings) -> CertificateSigner:
    if settings.ca_root_path is None or settings.ca_provisioner_key_path is None:
        raise ValueError("TELEHEALTH_CA_ROOT and TELEHEALTH_CA_PROVISIONER_KEY are required to issue certificates")
    return StepCaSigner(settings.ca_url, settings.ca_root_path, settings.ca_provisioner, settings.ca_provisioner_key_path)


def create_provisioning_app(
    settings: Settings | None = None, signer: CertificateSigner | None = None, clock: Clock = _utcnow
) -> FastAPI:
    settings = settings or Settings.from_env()
    signer = signer or default_signer(settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        pool = open_pool(settings.control_database_url, settings)
        app.state.pool = pool
        app.state.authorizer = Authorizer(pool, settings)
        try:
            yield
        finally:
            pool.close()

    app = FastAPI(title="Track A provisioning", lifespan=lifespan)

    def unavailable(reason: str, status: int = 503) -> JSONResponse:
        return JSONResponse(
            {"status": "unavailable", "reason": reason},
            status_code=status,
            headers={"Retry-After": str(settings.retry_after_s)},
        )

    def refuse(rejection: Rejection) -> JSONResponse:
        return JSONResponse(
            {"status": "rejected", "reason": rejection.reason, "detail": rejection.detail}, status_code=rejection.status
        )

    async def guarded(work) -> JSONResponse:  # noqa: ANN001 - a zero-argument callable run off the event loop
        try:
            return JSONResponse(await run_in_threadpool(work))
        except Rejection as rejection:
            log.info("rejected %s %s: %s", rejection.status, rejection.reason, rejection.detail)
            return refuse(rejection)
        except SigningError as error:
            log.error("certificate authority failed: %s", error)
            return unavailable("ca_unavailable", 502)
        except _UNAVAILABLE as error:
            log.warning("control store unavailable: %s", error)
            return unavailable("database_unavailable")

    @app.post("/v1/provision")
    async def provision(request: Request) -> JSONResponse:
        document = await _read_document(request)  # a refusal here is a Rejection: turn it into a response too
        return await guarded(lambda: _provision(request.app.state.pool, signer, document, clock()))

    @app.post("/v1/certificates/renew")
    async def renew(request: Request) -> JSONResponse:
        identity = client_certificate(request.headers)
        document = await _read_document(request)
        return await guarded(lambda: _renew(request.app.state.pool, request.app.state.authorizer, signer, identity, document, clock()))

    @app.exception_handler(Rejection)
    async def rejected(_request: Request, rejection: Rejection) -> JSONResponse:
        return refuse(rejection)

    @app.get("/healthz")
    async def healthz(request: Request) -> JSONResponse:
        def ping() -> None:
            with request.app.state.pool.connection() as conn:
                conn.execute("SELECT 1")

        try:
            await run_in_threadpool(ping)
        except _UNAVAILABLE:
            return unavailable("database_unavailable")
        return JSONResponse({"status": "ok"})

    return app


def _provision(pool, signer: CertificateSigner, document: dict[str, object], now: datetime) -> dict[str, object]:  # noqa: ANN001
    token = _text(document, "claim_token")
    csr_pem = _text(document, "csr")
    common_name = _check_csr(csr_pem)
    with pool.connection() as conn:
        reporter_id, issued = registry.redeem_claim(
            conn, token, now, common_name, lambda reporter_id: _issue(signer, csr_pem, reporter_id)
        )
    log.info("reporter %s paired, certificate %s", reporter_id, issued.serial)
    return _answer(reporter_id, issued)


def _renew(pool, authorizer: Authorizer, signer: CertificateSigner, identity, document: dict[str, object], now: datetime) -> dict[str, object]:  # noqa: ANN001
    grant = authorizer.grant_for(identity, now)
    csr_pem = _text(document, "csr")
    if _check_csr(csr_pem) != grant.reporter_id:
        raise Rejection(422, "csr_subject_mismatch", "the CSR's common name must be the reporter id of the certificate")
    issued = _issue(signer, csr_pem, grant.reporter_id)
    with pool.connection() as conn:
        registry.record_renewal(conn, grant.reporter_id, issued, now)
    log.info("reporter %s renewed, certificate %s", grant.reporter_id, issued.serial)
    return _answer(grant.reporter_id, issued)


def _issue(signer: CertificateSigner, csr_pem: str, reporter_id: str) -> IssuedCertificate:
    """Sign, then check that what came back is what was asked for: this reporter's name on the CSR's key."""
    issued = signer.sign(csr_pem, reporter_id)
    csr = x509.load_pem_x509_csr(csr_pem.encode())
    wanted_key = csr.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    if issued.common_name != reporter_id or issued.public_key_der != wanted_key:
        raise SigningError("the CA returned a certificate for another subject or key")
    return issued


def _answer(reporter_id: str, issued: IssuedCertificate) -> dict[str, object]:
    return {
        "reporter_id": reporter_id,
        "certificate": issued.certificate_pem,
        "chain": issued.chain_pem,
        "serial": issued.serial,
        "not_before": issued.not_before.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "not_after": issued.not_after.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def _check_csr(csr_pem: str) -> str:
    """The CSR's common name, once it is a well-formed request with a key worth certifying."""
    try:
        csr = x509.load_pem_x509_csr(csr_pem.encode())
        names = csr.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
        if len(names) != 1:
            raise ValueError("the CSR needs exactly one common name")
        if not csr.is_signature_valid:
            raise ValueError("the CSR signature does not verify")
        key = csr.public_key()
        strong = (isinstance(key, ec.EllipticCurvePublicKey) and key.curve.name in ("secp256r1", "secp384r1")) or (
            isinstance(key, rsa.RSAPublicKey) and key.key_size >= MIN_RSA_BITS
        )
        if not strong:
            raise ValueError("the CSR key must be EC P-256 or P-384, or RSA of at least 2048 bits")
        return str(names[0].value)
    except ValueError as error:
        raise Rejection(422, "invalid_csr", str(error)) from error


def _text(document: dict[str, object], key: str) -> str:
    value = document.get(key)
    if not isinstance(value, str) or not value:
        raise Rejection(422, "schema_violation", f"{key} must be a non-empty string")
    return value


async def _read_document(request: Request) -> dict[str, object]:
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_BODY_BYTES:
            raise Rejection(413, "payload_too_large", f"body exceeds {MAX_BODY_BYTES} bytes")
        chunks.append(chunk)
    try:
        document = json.loads(b"".join(chunks))
    except (ValueError, RecursionError) as error:
        raise Rejection(422, "invalid_json", str(error)) from error
    if not isinstance(document, dict):
        raise Rejection(422, "schema_violation", "the body must be a JSON object")
    return document
