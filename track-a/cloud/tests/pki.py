"""A throwaway certificate authority for tests: the signer the provisioning service is given instead of step-ca."""

from __future__ import annotations

import threading
from datetime import UTC, datetime, timedelta

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.x509.oid import NameOID

from telehealth_cloud.ca import IssuedCertificate, SigningError, describe


def make_csr(common_name: str, key: object | None = None) -> tuple[str, object]:
    key = key or ec.generate_private_key(ec.SECP256R1())
    csr = (
        x509.CertificateSigningRequestBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)]))
        .sign(key, hashes.SHA256())
    )
    return csr.public_bytes(serialization.Encoding.PEM).decode(), key


def weak_csr(common_name: str) -> str:
    return make_csr(common_name, rsa.generate_private_key(65537, 1024))[0]


class FakeCa:
    """Root and intermediate CA that sign what they are asked to. Counts calls, can fail or be slow."""

    def __init__(self, lifetime: timedelta = timedelta(days=7), delay_s: float = 0.0) -> None:
        self.lifetime = lifetime
        self.delay_s = delay_s
        self.fail = False
        self.calls = 0
        self._lock = threading.Lock()
        self._root_key = ec.generate_private_key(ec.SECP256R1())
        self.root = self._ca_certificate("Test root", self._root_key, None, self._root_key, "Test root")
        self._key = ec.generate_private_key(ec.SECP256R1())
        self.intermediate = self._ca_certificate("Test intermediate", self._key, self._root_key, self._key, "Test root")

    @staticmethod
    def _ca_certificate(name: str, key: object, issuer_key: object | None, _key: object, issuer_name: str) -> x509.Certificate:
        now = datetime.now(UTC)
        builder = (
            x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)]))
            .issuer_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, issuer_name)]))
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(days=1))
            .not_valid_after(now + timedelta(days=365))
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        )
        return builder.sign(issuer_key or key, hashes.SHA256())

    def certificate(self, csr_pem: str, common_name: str, not_before: datetime, not_after: datetime) -> IssuedCertificate:
        csr = x509.load_pem_x509_csr(csr_pem.encode())
        leaf = (
            x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)]))
            .issuer_name(self.intermediate.subject)
            .public_key(csr.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(not_before)
            .not_valid_after(not_after)
            .sign(self._key, hashes.SHA256())
        )
        pem = lambda cert: cert.public_bytes(serialization.Encoding.PEM).decode()  # noqa: E731
        return describe(pem(leaf), pem(self.intermediate))

    def sign(self, csr_pem: str, common_name: str) -> IssuedCertificate:
        with self._lock:
            self.calls += 1
        if self.delay_s:
            import time

            time.sleep(self.delay_s)
        if self.fail:
            raise SigningError("the test CA is down")
        now = datetime.now(UTC)
        return self.certificate(csr_pem, common_name, now - timedelta(minutes=1), now + self.lifetime)


class WrongSubjectCa(FakeCa):
    """A CA that ignores what it was asked and certifies another name."""

    def sign(self, csr_pem: str, common_name: str) -> IssuedCertificate:
        return super().sign(csr_pem, "someone-else")
