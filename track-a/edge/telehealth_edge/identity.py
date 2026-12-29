"""The Pi's identity towards the cloud: pairing, the client certificate and its renewal
(docs/track-a/cloud-design.md section 3).

The private key is made here and never leaves the Pi; only a CSR is sent. Everything the uplink needs
lives in one directory, readable by the uplink's account only:

    identity.pem   private key, client certificate and the issuing CA, in one file so that replacing it
                   is a single atomic rename (a key and a certificate in two files could be torn apart)
    ca.pem         the project root CA that signs the cloud's TLS certificates

The common name of the certificate is the reporter id the operator registered. `reporter_id` is a
setting of the operator, not a property of the USB port or of the UNO.
"""

from __future__ import annotations

import http.client
import json
import logging
import os
import re
import ssl
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from .httpclient import NoRedirect

log = logging.getLogger(__name__)

IDENTITY_FILE = "identity.pem"
CA_FILE = "ca.pem"
PROVISION_PATH = "/v1/provision"
RENEW_PATH = "/v1/certificates/renew"
REQUEST_TIMEOUT_S = 20.0

_CERTIFICATE_RE = re.compile(rb"-----BEGIN CERTIFICATE-----.+?-----END CERTIFICATE-----", re.DOTALL)

# POST a JSON document to a path of the cloud and return the JSON answer.
Send = Callable[[str, dict[str, object]], dict[str, object]]


class IdentityError(Exception):
    """The Pi has no usable identity, or the cloud refused to give it one."""


@dataclass(frozen=True)
class Validity:
    not_before: datetime
    not_after: datetime

    @property
    def midpoint(self) -> datetime:
        return self.not_before + (self.not_after - self.not_before) / 2

    def renewal_due(self, now: datetime) -> bool:
        """Half of the lifetime is over: time to ask for the next certificate while this one still works."""
        return now >= self.midpoint

    def expired(self, now: datetime) -> bool:
        return now >= self.not_after


def new_key_and_csr(reporter_id: str) -> tuple[ec.EllipticCurvePrivateKey, str]:
    key = ec.generate_private_key(ec.SECP256R1())
    csr = (
        x509.CertificateSigningRequestBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, reporter_id)]))
        .sign(key, hashes.SHA256())
    )
    return key, csr.public_bytes(serialization.Encoding.PEM).decode()


def read_validity(identity_dir: Path) -> Validity:
    """Validity of the client certificate (the first certificate in `identity.pem`)."""
    leaf = _leaf(_read(identity_dir / IDENTITY_FILE))
    return Validity(leaf.not_valid_before_utc, leaf.not_valid_after_utc)


def read_reporter_id(identity_dir: Path) -> str:
    return _reporter_of(_leaf(_read(identity_dir / IDENTITY_FILE)))


def _reporter_of(leaf: x509.Certificate) -> str:
    names = leaf.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
    if len(names) != 1:
        raise IdentityError("the client certificate must name exactly one reporter")
    return str(names[0].value)


def enroll(identity_dir: Path, reporter_id: str, claim_token: str, send: Send, ca_pem: bytes | None = None) -> Validity:
    """Exchange a claim token for a certificate. Nothing is written unless the whole exchange succeeds."""
    key, csr = new_key_and_csr(reporter_id)
    answer = send(PROVISION_PATH, {"claim_token": claim_token, "csr": csr})
    _install(identity_dir, reporter_id, key, answer, ca_pem)
    return read_validity(identity_dir)


def renew(identity_dir: Path, send: Send) -> Validity:
    """Replace the certificate with a new one (and a new key) while the current one is still valid.

    The cloud keeps both valid until the old one expires, so uploads in flight are not interrupted."""
    reporter_id = read_reporter_id(identity_dir)
    key, csr = new_key_and_csr(reporter_id)
    _install(identity_dir, reporter_id, key, send(RENEW_PATH, {"csr": csr}), None)
    return read_validity(identity_dir)


def _install(
    identity_dir: Path, reporter_id: str, key: ec.EllipticCurvePrivateKey, answer: dict[str, object], ca_pem: bytes | None
) -> None:
    """Put a new key and certificate in place, or change nothing.

    The certificate must be for the key made here and name this Pi's reporter. The new files are written
    beside the old ones and the identity is loaded as a TLS identity before anything replaces anything: a
    chain that cannot be loaded never takes the place of one that works. Every failure is an
    `IdentityError`, so a caller that carries on without the renewal has one thing to catch."""
    certificate, chain = answer.get("certificate"), answer.get("chain")
    if not isinstance(certificate, str) or not isinstance(chain, str):
        raise IdentityError("the cloud's answer has no certificate")
    leaf = _leaf(certificate.encode())
    if _public_key_der(leaf.public_key()) != _public_key_der(key.public_key()):
        raise IdentityError("the certificate is for another key than the one generated here")
    if (named := _reporter_of(leaf)) != reporter_id:
        raise IdentityError(f"the certificate names {named!r}, not this Pi's reporter {reporter_id!r}")
    key_pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    # Join with a newline: a certificate without a trailing one must not swallow the chain's first line.
    bundle = key_pem + ("\n".join(part.strip() for part in (certificate, chain) if part.strip()) + "\n").encode()
    staged: list[tuple[Path, Path]] = []  # (written beside, final name)
    try:
        try:
            identity_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            if ca_pem is not None:
                staged.append((_stage(identity_dir / CA_FILE, ca_pem, 0o644), identity_dir / CA_FILE))
            staged.append((_stage(identity_dir / IDENTITY_FILE, bundle, 0o600), identity_dir / IDENTITY_FILE))
            _check_loadable(staged[-1][0])
            for written, final in staged:
                os.replace(written, final)
        finally:
            for written, _ in staged:  # what was not renamed, a failed install included
                written.unlink(missing_ok=True)
    except OSError as error:
        raise IdentityError(f"could not store the new identity in {identity_dir}: {error}") from error


def _check_loadable(path: Path) -> None:
    """The file must load as a TLS client identity: the chain parses and the key belongs to the certificate."""
    try:
        ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT).load_cert_chain(str(path))
    except (ssl.SSLError, OSError) as error:
        raise IdentityError(f"the new certificate chain cannot be loaded, nothing was replaced: {error}") from error


def _public_key_der(public_key: object) -> bytes:
    return public_key.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)  # type: ignore[attr-defined]


def _stage(path: Path, data: bytes, mode: int) -> Path:
    """Write `data` to a new file beside `path`, with `mode`, flushed to disk; `os.replace` makes it live.

    Each call has a file of its own: an install that runs while another one does (`enroll` while the uplink
    renews) never shares a half-written file with it."""
    descriptor, name = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".new")
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            os.fchmod(handle.fileno(), mode)  # the umask must not widen a private key's permissions
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    return temporary


def _read(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except OSError as error:
        raise IdentityError(f"no client identity at {path}: run `telehealth-edge enroll` ({error})") from error


def _leaf(pem: bytes) -> x509.Certificate:
    match = _CERTIFICATE_RE.search(pem)
    if match is None:
        raise IdentityError("no certificate in the identity file")
    try:
        return x509.load_pem_x509_certificate(match.group(0))
    except ValueError as error:
        raise IdentityError(f"the certificate cannot be read: {error}") from error


def require_https(url: str) -> None:
    """Pairing sends a claim token and renewal a CSR: both stay off plain http."""
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError as error:
        raise IdentityError(f"{url!r} is not a URL: {error}") from error
    if parts.scheme != "https" or not parts.hostname:
        raise IdentityError(f"pairing needs an https URL with a host, got {url!r}: the claim token must not travel in the clear")


def https_sender(base_url: str, context: ssl.SSLContext) -> Send:
    """POST JSON over TLS with the given context (which holds the client certificate, if any).

    Every failure, a reply cut off half way included, is an `IdentityError`."""
    require_https(base_url)
    opener = urllib.request.build_opener(NoRedirect, urllib.request.HTTPSHandler(context=context))

    def send(path: str, document: dict[str, object]) -> dict[str, object]:
        request = urllib.request.Request(
            base_url.rstrip("/") + path, data=json.dumps(document).encode(), method="POST", headers={"Content-Type": "application/json"}
        )
        try:
            with opener.open(request, timeout=REQUEST_TIMEOUT_S) as reply:
                answer = json.loads(reply.read())
        except urllib.error.HTTPError as error:
            raise IdentityError(f"the cloud answered {error.code} {_refusal(error)}".strip()) from error
        except (OSError, ValueError, http.client.HTTPException) as error:
            raise IdentityError(f"could not reach the cloud: {error!r}") from error
        if not isinstance(answer, dict):
            raise IdentityError("the cloud's answer is not a JSON object")
        return answer

    return send


def _refusal(error: urllib.error.HTTPError) -> str:
    """The cloud's own reason for a refusal, when it sent one."""
    try:
        body = json.loads(error.read() or b"{}")
    except (OSError, ValueError, http.client.HTTPException):
        return ""
    return f"{body.get('reason')}: {body.get('detail')}" if isinstance(body, dict) else ""


def server_context(identity_dir: Path) -> ssl.SSLContext:
    """TLS that trusts only the project CA when `ca.pem` exists (the system roots otherwise)."""
    ca = identity_dir / CA_FILE
    return ssl.create_default_context(cafile=str(ca) if ca.exists() else None)


class ClientTls:
    """The client TLS context for the uplink. Rebuilt when `identity.pem` is replaced by a renewal."""

    def __init__(self, identity_dir: Path) -> None:
        self.identity_dir = identity_dir
        self._stamp: tuple[int, int] | None = None
        self._context: ssl.SSLContext | None = None
        self.context()  # fail at start-up, with a clear message, when the Pi is not enrolled

    def context(self) -> ssl.SSLContext:
        path = self.identity_dir / IDENTITY_FILE
        try:
            status = path.stat()
        except OSError as error:
            raise IdentityError(f"no client identity at {path}: run `telehealth-edge enroll` ({error})") from error
        stamp = (status.st_ino, status.st_mtime_ns)
        if self._context is None or stamp != self._stamp:
            context = server_context(self.identity_dir)
            try:
                context.load_cert_chain(str(path))
            except (ssl.SSLError, OSError) as error:
                raise IdentityError(f"the identity file {path} is unusable: {error}") from error
            self._context, self._stamp = context, stamp
        return self._context
