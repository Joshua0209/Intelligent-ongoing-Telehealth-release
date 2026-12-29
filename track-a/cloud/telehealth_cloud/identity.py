"""Who is calling, as the TLS terminator reports it.

The mTLS handshake happens in front of the service (an ALB in AWS, nginx in the local stack). The
terminator verifies the client certificate against the project CA and forwards two facts as headers,
named as the ALB names them. The service trusts those headers because it is reachable only through the
terminator. nginx overwrites them on every request. AWS does not document whether the ALB drops or
overwrites a copy the client sent, so a header that arrives twice is refused rather than resolved by
position: whichever copy the ALB did not write came from the client. Nothing in the request body names
the caller.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from cryptography import x509
from cryptography.x509.oid import NameOID

from telehealth_cloud.batch import Rejection

SERIAL_HEADER = "x-amzn-mtls-clientcert-serial-number"
SUBJECT_HEADER = "x-amzn-mtls-clientcert-subject"


@dataclass(frozen=True)
class ClientCertificate:
    serial: str  # lower-case hex without leading zeros, the form the registry stores
    common_name: str  # the reporter id the CA wrote into the certificate


def normalize_serial(text: str) -> str:
    """Hex in either case, with or without leading zeros, in the one form the registry stores."""
    return format(int(text.strip(), 16), "x")


def _forwarded(headers: Mapping[str, str], name: str) -> str | None:
    """The one value of a forwarded header; a repeated header is not a verified fact."""
    values = headers.getlist(name) if hasattr(headers, "getlist") else [v for v in [headers.get(name)] if v is not None]
    if len(values) > 1:
        raise Rejection(401, "client_certificate_invalid", f"{name} was sent {len(values)} times")
    return values[0] if values else None


def client_certificate(headers: Mapping[str, str]) -> ClientCertificate:
    """Read the forwarded certificate facts; 401 when there are none (the request skipped the terminator)."""
    serial, subject = _forwarded(headers, SERIAL_HEADER), _forwarded(headers, SUBJECT_HEADER)
    if not serial or not subject:
        raise Rejection(401, "client_certificate_required", "no verified client certificate was forwarded")
    try:
        name = x509.Name.from_rfc4514_string(subject)
        common_names = name.get_attributes_for_oid(NameOID.COMMON_NAME)
        if len(common_names) != 1:
            raise ValueError("expected exactly one CN")
        return ClientCertificate(normalize_serial(serial), str(common_names[0].value))
    except ValueError as error:
        raise Rejection(401, "client_certificate_invalid", str(error)) from error
