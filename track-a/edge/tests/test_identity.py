"""Pairing, the client certificate and its renewal on the Pi, and the uplink's use of them."""

from __future__ import annotations

import errno
import json
import ssl
import stat
import threading
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from cryptography import x509

from telehealth_edge import cli, identity
from telehealth_edge.config import Settings
from telehealth_edge.ingest import Ingestor
from telehealth_edge.store import Store
from telehealth_edge.uplink import RENEW_RETRY_S, Response, Uplink, post_batch, run_uplink

from .conftest import FakeClock, boot_line, rows, sample_line
from .pki import Ca
from .test_uplink import Cloud, receipt

REPORTER = "rp-001"


class Sender:
    """Stands in for the cloud: records what the Pi sends and signs the CSR like the provisioning service."""

    def __init__(self, ca: Ca, **issue: object) -> None:
        self.ca, self.issue = ca, issue
        self.sent: list[tuple[str, dict[str, object]]] = []
        self.fail: identity.IdentityError | None = None

    def __call__(self, path: str, document: dict[str, object]) -> dict[str, object]:
        self.sent.append((path, document))
        if self.fail:
            raise self.fail
        return self.ca.sign_csr(str(document["csr"]), **self.issue)


@pytest.fixture
def ca() -> Ca:
    return Ca()


@pytest.fixture
def identity_dir(tmp_path: Path) -> Path:
    return tmp_path / "identity"


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def test_enrolling_keeps_the_private_key_on_the_pi_and_stores_it_privately(ca: Ca, identity_dir: Path):
    sender = Sender(ca)
    validity = identity.enroll(identity_dir, REPORTER, "the-claim-token", sender, ca.pem)

    path, document = sender.sent[0]
    assert path == "/v1/provision" and set(document) == {"claim_token", "csr"}
    assert "PRIVATE KEY" not in json.dumps(document)  # only the CSR travels
    pem = (identity_dir / "identity.pem").read_text()
    assert pem.startswith("-----BEGIN PRIVATE KEY-----") and pem.count("BEGIN CERTIFICATE") == 2
    assert (mode(identity_dir), mode(identity_dir / "identity.pem")) == (0o700, 0o600)
    assert (identity_dir / "ca.pem").read_bytes() == ca.pem
    assert identity.read_reporter_id(identity_dir) == REPORTER
    assert validity.not_after - validity.not_before > timedelta(days=6)


def test_a_refused_pairing_leaves_nothing_behind(ca: Ca, identity_dir: Path):
    sender = Sender(ca)
    sender.fail = identity.IdentityError("the cloud answered 403 claim_used")
    with pytest.raises(identity.IdentityError, match="claim_used"):
        identity.enroll(identity_dir, REPORTER, "spent", sender, ca.pem)
    assert not identity_dir.exists()


def test_a_certificate_for_another_key_is_not_installed(ca: Ca, identity_dir: Path):
    other = Ca()  # an answer carrying a certificate for a key this Pi never generated
    impostor = other.sign_csr(identity.new_key_and_csr(REPORTER)[1])
    with pytest.raises(identity.IdentityError, match="another key"):
        identity.enroll(identity_dir, REPORTER, "t", lambda *_: impostor, ca.pem)
    assert not identity_dir.exists()


@pytest.mark.parametrize("answer", [{}, {"certificate": "x"}, {"certificate": 1, "chain": 2}])
def test_an_answer_without_a_certificate_is_refused(identity_dir: Path, answer: dict[str, object]):
    with pytest.raises(identity.IdentityError, match="no certificate"):
        identity.enroll(identity_dir, REPORTER, "t", lambda *_: answer, None)


def test_renewal_is_due_at_half_of_the_lifetime():
    start = datetime(2026, 12, 1, tzinfo=UTC)
    validity = identity.Validity(start, start + timedelta(days=8))
    assert not validity.renewal_due(start + timedelta(days=4) - timedelta(seconds=1))
    assert validity.renewal_due(start + timedelta(days=4))
    assert not validity.expired(start + timedelta(days=8) - timedelta(seconds=1))
    assert validity.expired(start + timedelta(days=8))


def test_renewal_replaces_key_and_certificate_together_and_a_failure_keeps_the_old_pair(ca: Ca, identity_dir: Path):
    identity.enroll(identity_dir, REPORTER, "t", Sender(ca), ca.pem)
    before = (identity_dir / "identity.pem").read_bytes()

    failing = Sender(ca)
    failing.fail = identity.IdentityError("cloud unreachable")
    with pytest.raises(identity.IdentityError):
        identity.renew(identity_dir, failing)
    assert (identity_dir / "identity.pem").read_bytes() == before

    sender = Sender(ca)
    identity.renew(identity_dir, sender)
    after = (identity_dir / "identity.pem").read_bytes()
    assert sender.sent[0][0] == "/v1/certificates/renew" and set(sender.sent[0][1]) == {"csr"}
    assert after != before and identity.read_reporter_id(identity_dir) == REPORTER
    assert not list(identity_dir.glob("*.new"))
    assert mode(identity_dir / "identity.pem") == 0o600


def test_an_identity_that_is_missing_or_broken_is_reported_as_such(identity_dir: Path):
    with pytest.raises(identity.IdentityError, match="enroll"):
        identity.ClientTls(identity_dir)
    identity_dir.mkdir()
    (identity_dir / "identity.pem").write_text("not a pem")
    with pytest.raises(identity.IdentityError):
        identity.ClientTls(identity_dir)


def test_the_tls_context_follows_a_replaced_identity_file(ca: Ca, identity_dir: Path):
    identity.enroll(identity_dir, REPORTER, "t", Sender(ca), ca.pem)
    tls = identity.ClientTls(identity_dir)
    first = tls.context()
    assert tls.context() is first  # unchanged file: no reload on every request
    identity.renew(identity_dir, Sender(ca))
    assert tls.context() is not first


# -- real TLS: what the uplink presents and what it trusts --------------------------------------------


class MutualTlsCloud:
    """A local https server that demands a client certificate signed by `ca`, like the gateway does."""

    def __init__(self, ca: Ca, tmp: Path) -> None:
        certificate, key = ca.server_identity()
        (tmp / "server.pem").write_text(key + certificate)
        (tmp / "client-ca.pem").write_bytes(ca.pem)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(str(tmp / "server.pem"))
        context.load_verify_locations(str(tmp / "client-ca.pem"))
        context.verify_mode = ssl.CERT_REQUIRED
        outer = self
        self.subjects: list[str] = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                body = self.rfile.read(int(self.headers["Content-Length"]))
                peer = self.connection.getpeercert()
                outer.subjects.append(dict(item[0] for item in peer["subject"])["commonName"])
                answer = json.dumps(receipt(body)).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(answer)))
                self.end_headers()
                self.wfile.write(answer)

            def log_message(self, *args: object) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.socket = context.wrap_socket(self.server.socket, server_side=True)
        self.url = f"https://localhost:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


BODY = json.dumps({"device_id": "d", "deployment_id": "p", "batch_id": "b", "records": []}).encode()


@pytest.fixture
def cloud(ca: Ca, tmp_path: Path):
    server = MutualTlsCloud(ca, tmp_path)
    yield server
    server.close()


def test_the_uplink_presents_its_certificate_and_the_cloud_sees_the_reporter(ca: Ca, identity_dir: Path, cloud: MutualTlsCloud):
    identity.enroll(identity_dir, REPORTER, "t", Sender(ca), ca.pem)
    response = post_batch(cloud.url, BODY, identity.ClientTls(identity_dir).context())
    assert response.status == 200 and cloud.subjects == [REPORTER]


def test_a_pi_without_a_certificate_cannot_complete_the_handshake(ca: Ca, identity_dir: Path, cloud: MutualTlsCloud):
    identity_dir.mkdir()
    (identity_dir / "ca.pem").write_bytes(ca.pem)
    with pytest.raises(OSError):
        post_batch(cloud.url, BODY, identity.server_context(identity_dir))
    assert cloud.subjects == []


def test_the_uplink_trusts_only_the_project_ca_for_the_cloud(ca: Ca, identity_dir: Path, tmp_path: Path):
    identity.enroll(identity_dir, REPORTER, "t", Sender(ca), ca.pem)
    impostor = MutualTlsCloud(Ca("Someone else"), tmp_path)  # a server certificate from a CA the Pi was not given
    try:
        with pytest.raises(OSError, match="CERTIFICATE_VERIFY_FAILED|certificate verify failed"):
            post_batch(impostor.url, BODY, identity.ClientTls(identity_dir).context())
    finally:
        impostor.close()


# -- the uplink loop -------------------------------------------------------------------------------


@pytest.fixture
def bound(settings: Settings, identity_dir: Path) -> Settings:
    return replace(settings, deployment_id="install-042", cloud_url="https://cloud.test", identity_dir=identity_dir)


def uplink(store: Store, bound: Settings, clock: FakeClock, cloud: Cloud, sender: Sender) -> Uplink:
    return Uplink(store, bound, clock, post=cloud, renew_via=lambda _context: sender, jitter=lambda: 0.0)


@pytest.mark.parametrize("url", ["https://cloud.test", "HTTPS://cloud.test"])
def test_an_https_uplink_refuses_to_start_before_the_pi_is_paired(store: Store, bound: Settings, clock: FakeClock, ca: Ca, url: str):
    with pytest.raises(identity.IdentityError, match="enroll"):
        uplink(store, replace(bound, cloud_url=url), clock, Cloud(), Sender(ca))


def test_the_uplink_renews_at_half_life_and_only_then(store: Store, bound: Settings, clock: FakeClock, ca: Ca):
    issued_at = clock.now() - timedelta(hours=1)
    identity.enroll(bound.identity_dir, REPORTER, "t", Sender(ca, lifetime=timedelta(days=8), started=issued_at), ca.pem)
    half_life = clock.now() + timedelta(days=4)
    sender = Sender(ca, lifetime=timedelta(days=8), started=half_life)  # the certificate the cloud will issue then
    loop = uplink(store, bound, clock, Cloud(), sender)

    loop.renew_certificate_if_due()
    assert sender.sent == []  # one hour into eight days

    clock.advance(4 * 86400)  # the half-life of the first certificate
    loop.renew_certificate_if_due()
    assert [path for path, _ in sender.sent] == ["/v1/certificates/renew"]
    assert identity.read_validity(bound.identity_dir).not_before == half_life.replace(microsecond=0)

    loop.renew_certificate_if_due()
    assert len(sender.sent) == 1  # the new certificate is young again


def test_renewal_waits_for_a_trusted_clock_and_a_failed_renewal_does_not_stop_uploads(
    store: Store, bound: Settings, clock: FakeClock, ca: Ca, caplog: pytest.LogCaptureFixture
):
    identity.enroll(bound.identity_dir, REPORTER, "t", Sender(ca, lifetime=timedelta(hours=2), started=clock.now() - timedelta(hours=1)), ca.pem)
    ingestor = Ingestor(store, bound, clock, port="/dev/test-port")
    ingestor.start()
    ingestor.handle_line(boot_line())
    ingestor.handle_line(sample_line(0))
    sender = Sender(ca)
    cloud = Cloud()
    loop = uplink(store, bound, clock, cloud, sender)

    clock.set_synced(False)
    loop.renew_certificate_if_due()
    assert sender.sent == []  # the due check needs real time

    clock.set_synced(True)
    sender.fail = identity.IdentityError("cloud unreachable")
    loop.renew_certificate_if_due()
    loop.run_once()
    assert len(sender.sent) == 1 and "not renewed" in caplog.text
    assert len(cloud.bodies) == 1  # the batch still went out with the current certificate
    assert rows(store, "SELECT COUNT(*) AS n FROM uplink_batches WHERE state = 'accepted'")[0]["n"] == 1


def test_an_expired_certificate_is_reported_and_not_renewed(store: Store, bound: Settings, clock: FakeClock, ca: Ca, caplog: pytest.LogCaptureFixture):
    identity.enroll(bound.identity_dir, REPORTER, "t", Sender(ca, lifetime=timedelta(hours=1), started=clock.now() - timedelta(hours=2)), ca.pem)
    sender = Sender(ca)
    uplink(store, bound, clock, Cloud(), sender).renew_certificate_if_due()
    assert sender.sent == [] and "expired" in caplog.text and "enroll" in caplog.text


def test_plain_http_needs_no_identity(store: Store, settings: Settings, clock: FakeClock):
    plain = replace(settings, deployment_id="install-042", cloud_url="http://cloud.test")
    Uplink(store, plain, clock, post=Cloud()).run_once()  # no identity directory, no TLS, no error


# -- pairing and renewal when something goes wrong ---------------------------------------------------


@pytest.mark.parametrize("url", ["http://provision.test:8444", "ftp://provision.test", "provision.test:8444", "https://", "https:///v1"])
def test_pairing_and_renewal_refuse_a_url_that_is_not_https(url: str):
    with pytest.raises(identity.IdentityError, match="https"):
        identity.https_sender(url, ssl.create_default_context())


def test_enroll_never_contacts_a_plain_http_url(identity_dir: Path, capsys: pytest.CaptureFixture[str]):
    requests: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            requests.append(self.path)
            self.send_response(500)
            self.end_headers()

        def log_message(self, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with pytest.raises(SystemExit) as stopped:
            cli.main(
                [
                    "enroll",
                    "--identity-dir", str(identity_dir),
                    "--reporter-id", REPORTER,
                    "--claim-token", "secret",
                    "--provision-url", f"http://127.0.0.1:{server.server_address[1]}",
                ]
            )
    finally:
        server.shutdown()
        server.server_close()
    assert stopped.value.code == 1 and "https" in capsys.readouterr().out
    assert requests == [] and not identity_dir.exists()


def truncated_chain(ca: Ca):
    """The cloud's answer with a chain that was cut off: the certificate itself is fine."""

    def send(_path: str, document: dict[str, object]) -> dict[str, object]:
        answer = ca.sign_csr(str(document["csr"]))
        return {**answer, "chain": str(answer["chain"])[:60]}

    return send


def test_a_chain_that_cannot_be_loaded_does_not_replace_the_working_identity(ca: Ca, identity_dir: Path):
    identity.enroll(identity_dir, REPORTER, "t", Sender(ca), ca.pem)
    before = (identity_dir / "identity.pem").read_bytes()
    with pytest.raises(identity.IdentityError, match="cannot be loaded"):
        identity.renew(identity_dir, truncated_chain(ca))
    assert (identity_dir / "identity.pem").read_bytes() == before
    assert sorted(path.name for path in identity_dir.iterdir()) == ["ca.pem", "identity.pem"]
    identity.ClientTls(identity_dir)  # still loads


def test_a_chain_that_cannot_be_loaded_leaves_a_new_pi_unpaired(ca: Ca, identity_dir: Path):
    with pytest.raises(identity.IdentityError, match="cannot be loaded"):
        identity.enroll(identity_dir, REPORTER, "t", truncated_chain(ca), ca.pem)
    assert list(identity_dir.iterdir()) == []


def test_a_certificate_that_is_not_one_is_refused_as_an_identity_error(identity_dir: Path):
    broken = "-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----\n"
    with pytest.raises(identity.IdentityError, match="cannot be read"):
        identity.enroll(identity_dir, REPORTER, "t", lambda *_: {"certificate": broken, "chain": ""}, None)


def test_a_disk_that_fills_up_keeps_the_old_identity_and_leaves_no_partial_file(ca: Ca, identity_dir: Path, monkeypatch: pytest.MonkeyPatch):
    identity.enroll(identity_dir, REPORTER, "t", Sender(ca), ca.pem)
    before = (identity_dir / "identity.pem").read_bytes()

    def full(_descriptor: int) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr("telehealth_edge.identity.os.fsync", full)
    with pytest.raises(identity.IdentityError, match="could not store"):
        identity.renew(identity_dir, Sender(ca))
    assert (identity_dir / "identity.pem").read_bytes() == before
    assert sorted(path.name for path in identity_dir.iterdir()) == ["ca.pem", "identity.pem"]


def test_a_certificate_for_another_reporter_is_not_installed(ca: Ca, identity_dir: Path):
    def other_name(_path: str, document: dict[str, object]) -> dict[str, object]:
        csr = x509.load_pem_x509_csr(str(document["csr"]).encode())
        return {"certificate": ca.issue(csr.public_key(), "rp-other"), "chain": ca.pem.decode()}  # the right key, someone else's name

    with pytest.raises(identity.IdentityError, match="rp-other"):
        identity.enroll(identity_dir, REPORTER, "t", other_name, ca.pem)
    assert not identity_dir.exists()


def test_a_certificate_without_a_trailing_newline_does_not_swallow_the_chain(ca: Ca, identity_dir: Path):
    def bare(_path: str, document: dict[str, object]) -> dict[str, object]:
        answer = ca.sign_csr(str(document["csr"]))
        return {**answer, "certificate": str(answer["certificate"]).rstrip()}

    identity.enroll(identity_dir, REPORTER, "t", bare, ca.pem)
    assert (identity_dir / "identity.pem").read_text().count("\n-----BEGIN CERTIFICATE-----") == 2


def test_two_installs_never_share_a_staging_file(tmp_path: Path):
    first = identity._stage(tmp_path / "identity.pem", b"first", 0o600)
    second = identity._stage(tmp_path / "identity.pem", b"second", 0o600)
    assert first != second and (first.read_bytes(), second.read_bytes()) == (b"first", b"second")


class TlsCloud:
    """A local https endpoint, no client certificate needed, that answers every POST with `respond(handler)`."""

    def __init__(self, ca: Ca, tmp: Path, respond: Callable[[BaseHTTPRequestHandler], None]) -> None:
        certificate, key = ca.server_identity()
        (tmp / "tls-cloud.pem").write_text(key + certificate)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(str(tmp / "tls-cloud.pem"))
        self.requests = 0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                self.rfile.read(int(self.headers["Content-Length"]))
                outer.requests += 1
                respond(self)

            def log_message(self, *args: object) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.socket = context.wrap_socket(self.server.socket, server_side=True)
        self.url = f"https://localhost:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def cut_off(handler: BaseHTTPRequestHandler) -> None:
    """A reply that stops half way through the body it announced."""
    handler.send_response(200)
    handler.send_header("Content-Length", "4096")
    handler.end_headers()
    handler.wfile.write(b'{"certificate": "-----BEGIN CERT')


def test_a_redirect_from_the_cloud_is_not_followed(ca: Ca, tmp_path: Path):
    fetched: list[str] = []

    class Elsewhere(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            fetched.append(self.path)
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *args: object) -> None:
            pass

    plain = ThreadingHTTPServer(("127.0.0.1", 0), Elsewhere)
    threading.Thread(target=plain.serve_forever, daemon=True).start()

    def redirect(handler: BaseHTTPRequestHandler) -> None:
        handler.send_response(302)
        handler.send_header("Location", f"http://127.0.0.1:{plain.server_address[1]}/v1/provision")
        handler.end_headers()

    cloud = TlsCloud(ca, tmp_path, redirect)
    try:
        send = identity.https_sender(cloud.url, ssl.create_default_context(cadata=ca.pem.decode()))
        with pytest.raises(identity.IdentityError, match="302"):
            send(identity.PROVISION_PATH, {"claim_token": "secret", "csr": "x"})
    finally:
        cloud.close()
        plain.shutdown()
        plain.server_close()
    assert cloud.requests == 1 and fetched == []


def enrolled_with_renewal_due(bound: Settings, clock: FakeClock, ca: Ca) -> None:
    """A Pi whose certificate is half way through its two hours."""
    identity.enroll(bound.identity_dir, REPORTER, "t", Sender(ca, lifetime=timedelta(hours=2), started=clock.now() - timedelta(hours=1)), ca.pem)


def record_one_sample(store: Store, bound: Settings, clock: FakeClock) -> None:
    ingestor = Ingestor(store, bound, clock, port="/dev/test-port")
    ingestor.start()
    ingestor.handle_line(boot_line())
    ingestor.handle_line(sample_line(0))


def accepted(store: Store) -> int:
    return rows(store, "SELECT COUNT(*) AS n FROM uplink_batches WHERE state = 'accepted'")[0]["n"]


def test_a_renewal_reply_that_is_cut_off_does_not_stop_uploads(
    store: Store, bound: Settings, clock: FakeClock, ca: Ca, tmp_path: Path, caplog: pytest.LogCaptureFixture
):
    enrolled_with_renewal_due(bound, clock, ca)
    record_one_sample(store, bound, clock)
    before = (bound.identity_dir / "identity.pem").read_bytes()
    cloud = TlsCloud(ca, tmp_path, cut_off)
    try:
        loop = Uplink(store, bound, clock, post=Cloud(), renew_via=lambda context: identity.https_sender(cloud.url, context), jitter=lambda: 0.0)
        loop.renew_certificate_if_due()  # an escaping exception would fail the test here
        loop.run_once()
    finally:
        cloud.close()
    assert cloud.requests == 1 and "IncompleteRead" in caplog.text and "not renewed" in caplog.text
    assert accepted(store) == 1
    assert (bound.identity_dir / "identity.pem").read_bytes() == before


def test_a_disk_that_fills_up_during_renewal_does_not_stop_uploads(
    store: Store, bound: Settings, clock: FakeClock, ca: Ca, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    enrolled_with_renewal_due(bound, clock, ca)
    record_one_sample(store, bound, clock)
    before = (bound.identity_dir / "identity.pem").read_bytes()
    sender = Sender(ca)

    def full(_descriptor: int) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr("telehealth_edge.identity.os.fsync", full)
    loop = uplink(store, bound, clock, Cloud(), sender)
    loop.renew_certificate_if_due()
    loop.run_once()
    assert len(sender.sent) == 1 and "could not store" in caplog.text
    assert accepted(store) == 1
    assert (bound.identity_dir / "identity.pem").read_bytes() == before


def test_a_failed_renewal_is_tried_again_after_a_pause_not_every_cycle(store: Store, bound: Settings, clock: FakeClock, ca: Ca):
    enrolled_with_renewal_due(bound, clock, ca)
    sender = Sender(ca)
    sender.fail = identity.IdentityError("cloud unreachable")
    loop = uplink(store, bound, clock, Cloud(), sender)

    loop.renew_certificate_if_due()
    clock.advance(RENEW_RETRY_S - 1)
    loop.renew_certificate_if_due()
    assert len(sender.sent) == 1
    clock.advance(2)
    loop.renew_certificate_if_due()
    assert len(sender.sent) == 2


def test_renewal_and_its_retry_run_before_the_next_hourly_batch_cycle(
    store: Store, bound: Settings, clock: FakeClock, ca: Ca, monkeypatch: pytest.MonkeyPatch
) -> None:
    enrolled_with_renewal_due(bound, clock, ca)
    record_one_sample(store, bound, clock)
    actions: list[tuple[str, int]] = []
    waits: list[float] = []
    cloud = Cloud()

    def renew(_path: str, _document: dict[str, object]) -> dict[str, object]:
        actions.append(("renew", clock.mono_ms()))
        raise identity.IdentityError("cloud unreachable")

    def post(url: str, body: bytes) -> Response:
        actions.append(("batch", clock.mono_ms()))
        return cloud(url, body)

    class StopAfterRetry(threading.Event):
        def wait(self, timeout: float | None = None) -> bool:
            assert timeout is not None
            waits.append(timeout)
            if len(waits) == 1:
                clock.advance(timeout)
            else:
                self.set()
            return self.is_set()

    monkeypatch.setattr(identity, "https_sender", lambda _url, _context: renew)
    start = clock.mono_ms()
    run_uplink(replace(bound, batch_interval_s=3600), StopAfterRetry(), clock=clock, post=post)
    assert waits[0] == RENEW_RETRY_S
    assert actions == [("renew", start), ("batch", start), ("renew", start + int(RENEW_RETRY_S * 1000))]
    assert accepted(store) == 1


def test_a_batch_cycle_does_not_renew_a_due_certificate(store: Store, bound: Settings, clock: FakeClock, ca: Ca) -> None:
    enrolled_with_renewal_due(bound, clock, ca)
    record_one_sample(store, bound, clock)
    sender = Sender(ca)
    uplink(store, bound, clock, Cloud(), sender).run_once()
    assert sender.sent == []
    assert accepted(store) == 1
