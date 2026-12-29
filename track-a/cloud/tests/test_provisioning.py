"""Pairing a Pi with a claim token, and renewing its certificate (cloud-design.md section 3)."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from cryptography import x509
from fastapi.testclient import TestClient

from telehealth_cloud import registry
from telehealth_cloud.config import Settings
from telehealth_cloud.identity import SERIAL_HEADER, SUBJECT_HEADER
from telehealth_cloud.provisioning import create_provisioning_app

from .conftest import CERT_SERIAL, REPORTER, identity_headers
from .pki import FakeCa, WrongSubjectCa, make_csr, weak_csr

PROVISION = "/v1/provision"
RENEW = "/v1/certificates/renew"


@pytest.fixture
def ca() -> FakeCa:
    return FakeCa()


@pytest.fixture
def client(control_database_url: str, control, ca: FakeCa) -> Iterator[TestClient]:
    control.execute("UPDATE reporter SET status = 'pending'")
    control.execute("DELETE FROM reporter_certificate")
    with TestClient(create_provisioning_app(Settings(control_database_url=control_database_url, retry_after_s=2), signer=ca)) as test_client:
        yield test_client


def claim(control: psycopg.Connection, reporter: str = REPORTER, *, ttl: timedelta = timedelta(hours=24), at: datetime | None = None) -> str:
    return registry.create_claim(control, reporter, at or datetime.now(UTC), ttl)


def pair(client: TestClient, token: str, common_name: str = REPORTER):
    csr, key = make_csr(common_name)
    reply = client.post(PROVISION, json={"claim_token": token, "csr": csr})
    return reply, key


def certificates(control: psycopg.Connection) -> list[tuple]:
    return control.execute("SELECT serial, reporter_id FROM reporter_certificate ORDER BY issued_at").fetchall()


def test_a_claim_is_exchanged_for_a_certificate_and_activates_the_reporter(client: TestClient, control, ca: FakeCa):
    token = claim(control)
    reply, key = pair(client, token)

    assert reply.status_code == 200
    answer = reply.json()
    leaf = x509.load_pem_x509_certificate(answer["certificate"].encode())
    assert leaf.subject.rfc4514_string() == f"CN={REPORTER}"
    assert leaf.public_key().public_numbers() == key.public_key().public_numbers()  # the key never left the Pi
    assert format(leaf.serial_number, "x") == answer["serial"]
    assert "BEGIN CERTIFICATE" in answer["chain"] and "PRIVATE KEY" not in reply.text
    assert certificates(control) == [(answer["serial"], REPORTER)]
    assert control.execute("SELECT status FROM reporter").fetchone() == ("active",)
    assert control.execute("SELECT used_at IS NOT NULL FROM claim").fetchone() == (True,)


def test_only_the_hash_of_a_token_is_stored(client: TestClient, control):
    token = claim(control)
    stored = control.execute("SELECT token_hash FROM claim").fetchone()[0]
    assert token not in stored and stored == registry.hash_token(token)


def test_a_claim_works_once(client: TestClient, control, ca: FakeCa):
    token = claim(control)
    assert pair(client, token)[0].status_code == 200
    again, _ = pair(client, token)
    assert (again.status_code, again.json()["reason"]) == (403, "claim_used")
    assert len(certificates(control)) == 1 and ca.calls == 1


def test_an_unknown_or_expired_claim_gets_no_certificate(client: TestClient, control, ca: FakeCa):
    unknown, _ = pair(client, "not-a-real-token")
    assert (unknown.status_code, unknown.json()["reason"]) == (403, "claim_unknown")
    old = claim(control, ttl=timedelta(hours=1), at=datetime.now(UTC) - timedelta(hours=2))
    expired, _ = pair(client, old)
    assert (expired.status_code, expired.json()["reason"]) == (403, "claim_expired")
    assert ca.calls == 0 and certificates(control) == []


def test_a_csr_for_another_name_is_refused_and_leaves_the_claim_unspent(client: TestClient, control, ca: FakeCa):
    token = claim(control)
    wrong, _ = pair(client, token, common_name="rp-other")
    assert (wrong.status_code, wrong.json()["reason"]) == (422, "csr_subject_mismatch")
    assert ca.calls == 0
    assert pair(client, token)[0].status_code == 200


@pytest.mark.parametrize("csr", ["garbage", "-----BEGIN CERTIFICATE REQUEST-----\nAAAA\n-----END CERTIFICATE REQUEST-----\n", weak_csr(REPORTER)])
def test_a_csr_that_is_unreadable_or_weak_is_refused(client: TestClient, control, ca: FakeCa, csr: str):
    reply = client.post(PROVISION, json={"claim_token": claim(control), "csr": csr})
    assert (reply.status_code, reply.json()["reason"]) == (422, "invalid_csr")
    assert ca.calls == 0


@pytest.mark.parametrize("document", [[], {"csr": "x"}, {"claim_token": "x"}, {"claim_token": 1, "csr": "x"}])
def test_a_malformed_request_is_422(client: TestClient, document):
    assert client.post(PROVISION, json=document).status_code == 422
    assert client.post(PROVISION, content=b"{").status_code == 422


def test_when_the_ca_fails_the_claim_is_still_usable(client: TestClient, control, ca: FakeCa):
    token = claim(control)
    ca.fail = True
    down, _ = pair(client, token)
    assert (down.status_code, down.json()["reason"]) == (502, "ca_unavailable")
    assert certificates(control) == []
    assert control.execute("SELECT status FROM reporter").fetchone() == ("pending",)
    ca.fail = False
    assert pair(client, token)[0].status_code == 200


def test_a_certificate_for_another_subject_is_not_recorded(control_database_url: str, control):
    with TestClient(create_provisioning_app(Settings(control_database_url=control_database_url), signer=WrongSubjectCa())) as wrong:
        reply, _ = pair(wrong, claim(control))
    assert reply.status_code == 502
    assert certificates(control) == [(CERT_SERIAL, REPORTER)]  # only the seeded one


def test_a_reporter_that_was_disabled_cannot_pair(client: TestClient, control):
    token = claim(control)
    registry.disable_reporter(control, REPORTER)
    reply, _ = pair(client, token)
    assert (reply.status_code, reply.json()["reason"]) == (403, "reporter_disabled")
    with pytest.raises(ValueError, match="disabled"):
        claim(control)


def test_simultaneous_redemptions_of_one_claim_issue_one_certificate(control_database_url: str, control):
    slow = FakeCa(delay_s=0.3)
    token = claim(control)
    replies: list[int] = []
    with TestClient(create_provisioning_app(Settings(control_database_url=control_database_url), signer=slow)) as client:
        barrier = threading.Barrier(6)

        def redeem() -> None:
            csr, _ = make_csr(REPORTER)
            barrier.wait()
            replies.append(client.post(PROVISION, json={"claim_token": token, "csr": csr}).status_code)

        threads = [threading.Thread(target=redeem) for _ in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
    assert sorted(replies) == [200] + [403] * 5
    assert slow.calls == 1 and len(certificates(control)) == 2  # the seeded one and the new one


# -- renewal -------------------------------------------------------------------------------------


def paired(client: TestClient, control) -> str:
    reply, _ = pair(client, claim(control))
    return reply.json()["serial"]


def test_a_renewal_adds_a_certificate_and_the_old_one_keeps_working(client: TestClient, control):
    first = paired(client, control)
    csr, _ = make_csr(REPORTER)
    reply = client.post(RENEW, json={"csr": csr}, headers=identity_headers(first))
    assert reply.status_code == 200 and reply.json()["serial"] != first
    assert {serial for serial, _ in certificates(control)} == {first, reply.json()["serial"]}


def test_a_renewal_needs_the_certificate_of_the_reporter_it_names(client: TestClient, control):
    first = paired(client, control)
    other_csr, _ = make_csr("rp-other")
    mismatch = client.post(RENEW, json={"csr": other_csr}, headers=identity_headers(first))
    assert (mismatch.status_code, mismatch.json()["reason"]) == (422, "csr_subject_mismatch")
    anonymous = client.post(RENEW, json={"csr": make_csr(REPORTER)[0]}, headers={SERIAL_HEADER: "", SUBJECT_HEADER: ""})
    assert anonymous.status_code == 401
    unknown = client.post(RENEW, json={"csr": make_csr(REPORTER)[0]}, headers=identity_headers("deadbeef"))
    assert (unknown.status_code, unknown.json()["reason"]) == (403, "certificate_unknown")


def test_a_disabled_reporter_cannot_renew(control_database_url: str, client: TestClient, control):
    first = paired(client, control)
    registry.disable_reporter(control, REPORTER)
    with TestClient(create_provisioning_app(Settings(control_database_url=control_database_url), signer=FakeCa())) as fresh:  # no cached answer
        reply = fresh.post(RENEW, json={"csr": make_csr(REPORTER)[0]}, headers=identity_headers(first))
    assert (reply.status_code, reply.json()["reason"]) == (403, "reporter_not_active")
