"""The forwarded certificate headers: read as the ALB writes them, refused when repeated."""

from __future__ import annotations

import pytest
from starlette.datastructures import Headers

from telehealth_cloud.batch import Rejection
from telehealth_cloud.identity import SERIAL_HEADER, SUBJECT_HEADER, ClientCertificate, client_certificate


def headers(*pairs: tuple[str, str]) -> Headers:
    return Headers(raw=[(name.encode(), value.encode()) for name, value in pairs])


def test_an_alb_serial_in_upper_case_hex_and_rfc2253_subject_are_read():
    found = client_certificate(headers((SERIAL_HEADER, "03A5B1"), (SUBJECT_HEADER, "CN=rp-001,O=Telehealth")))
    assert found == ClientCertificate("3a5b1", "rp-001")


@pytest.mark.parametrize("repeated", [SERIAL_HEADER, SUBJECT_HEADER])
@pytest.mark.parametrize("copy_first", [True, False])
def test_a_repeated_certificate_header_is_401_whichever_copy_is_first(repeated: str, copy_first: bool):
    genuine = [(SERIAL_HEADER, "03A5B1"), (SUBJECT_HEADER, "CN=rp-001")]
    copy = [(repeated, "03A5B2" if repeated == SERIAL_HEADER else "CN=rp-002")]
    with pytest.raises(Rejection) as raised:
        client_certificate(headers(*(copy + genuine if copy_first else genuine + copy)))
    assert (raised.value.status, raised.value.reason) == (401, "client_certificate_invalid")
