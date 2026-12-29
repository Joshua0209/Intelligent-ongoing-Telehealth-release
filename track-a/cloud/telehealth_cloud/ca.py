"""The project CA: step-ca in the local stack (cloud-design.md section 2, "裝置 CA").

The provisioning service never holds a CA key. It holds a JWK provisioner key and asks step-ca to
sign with a one-time token (OTT) per request; step-ca checks the token against the public half, that
the CSR's subject is the token's subject, and applies its own lifetime limits. Swapping the CA for
AWS Private CA means another `CertificateSigner`, nothing else.
"""

from __future__ import annotations

import hashlib
import json
import ssl
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Protocol

import jwt
from cryptography import x509
from cryptography.hazmat.primitives import serialization

TOKEN_VALIDITY = timedelta(minutes=5)
REQUEST_TIMEOUT_S = 10.0


class SigningError(Exception):
    """The CA did not issue a certificate. Nothing was recorded; the same request can be retried."""


@dataclass(frozen=True)
class IssuedCertificate:
    certificate_pem: str  # the leaf
    chain_pem: str  # the issuing CA certificates the client must present with it
    serial: str  # lower-case hex without leading zeros
    not_before: datetime
    not_after: datetime
    common_name: str
    public_key_der: bytes


class CertificateSigner(Protocol):
    def sign(self, csr_pem: str, common_name: str) -> IssuedCertificate: ...


def describe(certificate_pem: str, chain_pem: str) -> IssuedCertificate:
    """Read the facts the registry and the checks need from the PEM the CA returned."""
    leaf = x509.load_pem_x509_certificate(certificate_pem.encode())
    names = leaf.subject.get_attributes_for_oid(x509.oid.NameOID.COMMON_NAME)
    return IssuedCertificate(
        certificate_pem=certificate_pem,
        chain_pem=chain_pem,
        serial=format(leaf.serial_number, "x"),
        not_before=leaf.not_valid_before_utc,
        not_after=leaf.not_valid_after_utc,
        common_name=str(names[0].value) if len(names) == 1 else "",
        public_key_der=leaf.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
        ),
    )


class StepCaSigner:
    def __init__(
        self,
        ca_url: str,
        root_path: Path,
        provisioner: str,
        key_path: Path,
    ) -> None:
        self._sign_url = ca_url.rstrip("/") + "/1.0/sign"
        self._provisioner = provisioner
        self._context = ssl.create_default_context(cafile=str(root_path))
        root = x509.load_pem_x509_certificate(root_path.read_bytes())
        self._root_fingerprint = hashlib.sha256(root.public_bytes(serialization.Encoding.DER)).hexdigest()
        jwk = json.loads(key_path.read_text())
        self._kid = jwk["kid"]
        self._key = jwt.algorithms.ECAlgorithm.from_jwk(jwk)

    def sign(self, csr_pem: str, common_name: str) -> IssuedCertificate:
        issued_at = datetime.now(UTC)
        token = jwt.encode(
            {
                "iss": self._provisioner,
                "sub": common_name,
                "aud": self._sign_url,
                "sans": [common_name],
                "sha": self._root_fingerprint,
                "jti": uuid.uuid4().hex,
                "iat": issued_at,
                "nbf": issued_at - timedelta(seconds=30),
                "exp": issued_at + TOKEN_VALIDITY,
            },
            self._key,
            algorithm="ES256",
            headers={"kid": self._kid},
        )
        request = urllib.request.Request(
            self._sign_url,
            data=json.dumps({"csr": csr_pem, "ott": token}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_S, context=self._context) as reply:
                body = json.loads(reply.read())
            return describe(body["crt"], body["ca"])
        except urllib.error.HTTPError as error:
            raise SigningError(f"CA answered {error.code}: {error.read()[:300]!r}") from error
        except (OSError, ValueError, KeyError) as error:  # connection failure, unreadable or incomplete answer
            raise SigningError(f"CA request failed: {error!r}") from error
