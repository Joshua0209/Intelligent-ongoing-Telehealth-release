"""C4 acceptance (cloud-design.md section 12, "憑證"): the certificate scenarios against the real local stack.
It also carries the one C3 check that needs the gateway: a heartbeat reaches the Device API only over mTLS.

Brings up the compose stack (step-ca as project CA, nginx as the mTLS gateway, Ingest, Device API, Query API, Grafana,
provisioning, the reconciler, both databases) under a throwaway project name and talks to it only through the gateway, like a Pi would.
Opt-in because it builds images and takes a few minutes:

    TELEHEALTH_STACK_TESTS=1 pytest tests/test_stack.py
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import socket
import subprocess
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import psycopg
import pytest
from cryptography.hazmat.primitives import serialization

from telehealth_cloud import registry
from telehealth_cloud.fake_pi import (
    HEARTBEAT_PATH,
    Response,
    make_batch,
    make_device_report,
    make_heartbeat,
    make_sample,
    post,
    tls_context,
)

from .pki import FakeCa, make_csr

pytestmark = pytest.mark.skipif(not os.environ.get("TELEHEALTH_STACK_TESTS"), reason="set TELEHEALTH_STACK_TESTS=1 (builds and runs the compose stack)")

CLOUD_DIR = Path(__file__).resolve().parent.parent
REVOCATION_LIMIT_S = 60  # cloud-design.md: revocation takes effect within 60 seconds
PASSWORD = "stack-test"
READER_PASSWORD = "stack-reader"
GRAFANA_PASSWORD = "stack-grafana"


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@dataclass(frozen=True)
class Enrolled:
    reporter: str
    device: str
    deployment: str
    identity: str  # PEM path: private key, certificate, issuing CA
    serial: str


@dataclass
class Stack:
    project: str
    env: dict[str, str]
    device_url: str
    provision_url: str
    root_ca: Path
    work: Path
    control: psycopg.Connection
    telemetry_url: str
    query_url: str = ""
    grafana_url: str = ""

    def compose(self, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["docker", "compose", "-p", self.project, *args], cwd=CLOUD_DIR, env={**os.environ, **self.env}, check=check, capture_output=True, text=True
        )

    def seed(self, reporter: str) -> tuple[str, str]:
        """Register a reporter with a UNO and a deployment of its own; returns (device, deployment)."""
        device, deployment = f"uno-{reporter}", f"dep-{reporter}"
        registry.create_device(self.control, device, "t1")
        registry.create_deployment(self.control, deployment, "t1", deployment)
        registry.create_reporter(self.control, reporter, "t1")
        registry.assign(self.control, reporter, device, deployment, datetime.now(UTC) - timedelta(days=2))
        return device, deployment

    def pair(self, reporter: str, token: str | None = None) -> tuple[Response, object]:
        csr, key = make_csr(reporter)
        token = token or registry.create_claim(self.control, reporter, datetime.now(UTC), timedelta(hours=1))
        request = urllib.request.Request(
            self.provision_url + "/v1/provision", data=json.dumps({"claim_token": token, "csr": csr}).encode(), method="POST", headers={"Content-Type": "application/json"}
        )
        try:
            with urllib.request.urlopen(request, context=tls_context(None, str(self.root_ca)), timeout=20) as reply:
                return Response(reply.status, json.loads(reply.read())), key
        except urllib.error.HTTPError as error:
            return Response(error.code, json.loads(error.read() or b"{}")), key

    def identity(self, name: str, key: object, certificate: str, chain: str) -> str:
        path = self.work / f"{name}.pem"
        pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()
        path.write_text(pem + certificate + chain)
        return str(path)

    def enroll(self, reporter: str) -> Enrolled:
        """Register a reporter and pair it for real, through the gateway and step-ca."""
        device, deployment = self.seed(reporter)
        return self.pair_identity(reporter, device, deployment)

    def pair_identity(self, reporter: str, device: str, deployment: str) -> Enrolled:
        reply, key = self.pair(reporter)
        assert reply.status == 200, reply.body
        identity = self.identity(reporter, key, reply.body["certificate"], reply.body["chain"])
        return Enrolled(reporter, device, deployment, identity, reply.body["serial"])

    def seed_two_deployments(self, reporter: str) -> tuple[str, str, str]:
        """One UNO that moved between deployments: the first assignment ended three days ago, the second is open.
        Returns (device, first deployment, second deployment)."""
        now = datetime.now(UTC)
        device, first, second = f"uno-{reporter}", f"dep-{reporter}-a", f"dep-{reporter}-b"
        registry.create_device(self.control, device, "t1")
        registry.create_deployment(self.control, first, "t1", first)
        registry.create_deployment(self.control, second, "t1", second)
        registry.create_reporter(self.control, reporter, "t1")
        registry.assign(self.control, reporter, device, first, now - timedelta(days=6))
        registry.end_assignment(self.control, device, now - timedelta(days=3))
        registry.assign(self.control, reporter, device, second, now - timedelta(days=3))
        return device, first, second

    def send_records(self, identity: str | None, device: str, deployment: str, batch_id: str, records: list[dict[str, object]], **kwargs) -> Response:
        body = make_batch(device, deployment, batch_id, datetime.now(UTC), records)
        return post(self.device_url, body, context=tls_context(identity, str(self.root_ca)), timeout=20, **kwargs)

    def send(self, identity: str | None, device: str, deployment: str, batch_id: str, **kwargs) -> Response:
        now = datetime.now(UTC)
        records = [make_sample("s1", seq, now - timedelta(seconds=30 - seq)) for seq in range(3)]
        return self.send_records(identity, device, deployment, batch_id, records, **kwargs)

    def stored_batches(self) -> set[str]:
        with psycopg.connect(self.telemetry_url) as conn:
            return {row[0] for row in conn.execute("SELECT batch_id FROM batch_receipt")}


@pytest.fixture(scope="module")
def stack(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Stack]:
    if shutil.which("docker") is None:
        pytest.fail("docker is required for the stack tests")
    work = tmp_path_factory.mktemp("stack")
    ports = {
        "TELEHEALTH_DEVICE_PORT": free_port(), "TELEHEALTH_PROVISION_PORT": free_port(), "TELEHEALTH_QUERY_PORT": free_port(),
        "TELEHEALTH_GRAFANA_PORT": free_port(), "TELEHEALTH_DB_PORT": free_port(), "TELEHEALTH_CONTROL_DB_PORT": free_port(),
    }
    env = {name: str(port) for name, port in ports.items()} | {
        "TELEHEALTH_DB_PASSWORD": PASSWORD,
        "TELEHEALTH_READER_PASSWORD": READER_PASSWORD,
        "TELEHEALTH_GRAFANA_ADMIN_PASSWORD": GRAFANA_PASSWORD,
    }
    project = f"telehealth-stack-{os.getpid()}"
    handle = Stack(project, env, "", "", work / "root_ca.crt", work, None, "")  # type: ignore[arg-type]
    try:
        handle.compose("up", "-d", "--build", "--wait")
        handle.compose("cp", "ca:/home/step/certs/root_ca.crt", str(handle.root_ca))
        handle.device_url = f"https://localhost:{ports['TELEHEALTH_DEVICE_PORT']}"
        handle.provision_url = f"https://localhost:{ports['TELEHEALTH_PROVISION_PORT']}"
        handle.query_url = f"https://localhost:{ports['TELEHEALTH_QUERY_PORT']}"
        handle.grafana_url = f"http://127.0.0.1:{ports['TELEHEALTH_GRAFANA_PORT']}"
        handle.telemetry_url = f"postgresql://telehealth:{PASSWORD}@127.0.0.1:{ports['TELEHEALTH_DB_PORT']}/telehealth"
        control_url = f"postgresql://telehealth:{PASSWORD}@127.0.0.1:{ports['TELEHEALTH_CONTROL_DB_PORT']}/telehealth_control"
        handle.control = psycopg.connect(control_url, autocommit=True)
        registry.create_tenant(handle.control, "t1", "Tenant one")
        yield handle
    except subprocess.CalledProcessError as error:
        pytest.fail(f"compose failed: {error.stderr}")
    finally:
        if handle.control is not None:
            handle.control.close()
        handle.compose("logs", "--no-color", "--tail", "40", check=False)
        handle.compose("down", "-v", "--remove-orphans", check=False)


def send(stack: Stack, who: Enrolled | None, batch_id: str, identity: str | None = None, **kwargs) -> Response:
    """Deliver one batch for `who`'s device, presenting `identity` (default: their own certificate)."""
    return stack.send(identity or (who.identity if who else None), who.device, who.deployment, batch_id, **kwargs)


def test_a_paired_pi_delivers_over_mutual_tls_and_the_batch_is_stored(stack: Stack):
    pi = stack.enroll("rp-1")
    reply = send(stack, pi, "paired-1")
    assert (reply.status, reply.body["status"]) == (200, "accepted")
    assert "paired-1" in stack.stored_batches()
    assert stack.control.execute("SELECT status FROM reporter WHERE reporter_id = 'rp-1'").fetchone() == ("active",)
    assert stack.control.execute("SELECT serial FROM reporter_certificate WHERE reporter_id = 'rp-1'").fetchone() == (pi.serial,)


def test_the_claim_token_cannot_be_used_twice_against_the_real_ca(stack: Stack):
    stack.seed("rp-claim")
    token = registry.create_claim(stack.control, "rp-claim", datetime.now(UTC), timedelta(hours=1))
    assert stack.pair("rp-claim", token)[0].status == 200
    again = stack.pair("rp-claim", token)[0]
    assert (again.status, again.body["reason"]) == (403, "claim_used")


def test_no_certificate_or_one_from_an_unknown_ca_gets_no_http_answer(stack: Stack):
    pi = stack.enroll("rp-ca")
    before = stack.stored_batches()
    with pytest.raises(OSError):
        stack.send(None, pi.device, pi.deployment, "no-cert")

    rogue = FakeCa()  # a CA of the attacker's own, issuing a well-formed certificate for the same name
    csr, key = make_csr(pi.reporter)
    issued = rogue.sign(csr, pi.reporter)
    stranger = stack.identity("stranger", key, issued.certificate_pem, issued.chain_pem)
    with pytest.raises(OSError):
        send(stack, pi, "unknown-ca", identity=stranger)
    assert stack.stored_batches() == before
    assert send(stack, pi, "still-fine").status == 200  # the real identity is unaffected


def test_a_heartbeat_reaches_the_device_api_only_through_the_certificate_and_returns_the_configuration(stack: Stack):
    pi = stack.enroll("rp-hb")
    body = make_heartbeat(datetime.now(UTC), [make_device_report(pi.device, pi.deployment, [])])
    context = tls_context(pi.identity, str(stack.root_ca))
    reply = post(stack.device_url, body, context=context, timeout=20, path=HEARTBEAT_PATH)
    assert reply.status == 200 and reply.body["recorded"] is True
    assert reply.body["config"]["config_version"] == "edge-default-v1" and reply.body["ignored_devices"] == []
    assert stack.control.execute("SELECT reporter_id FROM device_presence").fetchall() == [("rp-hb",)]

    with pytest.raises(OSError):  # no certificate: no HTTP answer at all, and nothing recorded for anyone
        post(stack.device_url, body, context=tls_context(None, str(stack.root_ca)), timeout=20, path=HEARTBEAT_PATH)
    assert stack.control.execute("SELECT count(*) FROM device_presence").fetchone() == (1,)


def forge(stack: Stack, name: str, reporter: str, not_before: datetime, not_after: datetime) -> str:
    """A client certificate for `reporter` signed by the project CA's own intermediate, with chosen validity."""
    fmt = "%Y-%m-%dT%H:%M:%SZ"
    stack.compose(
        "exec", "-T", "ca", "step", "certificate", "create", reporter, f"/tmp/{name}.crt", f"/tmp/{name}.key", "--profile", "leaf",
        "--ca", "/home/step/certs/intermediate_ca.crt", "--ca-key", "/home/step/secrets/intermediate_ca_key",
        "--ca-password-file", "/home/step/secrets/password", "--no-password", "--insecure", "--force",
        "--not-before", not_before.strftime(fmt), "--not-after", not_after.strftime(fmt),
    )  # fmt: skip
    crt, key = stack.work / f"{name}.crt", stack.work / f"{name}.key"
    stack.compose("cp", f"ca:/tmp/{name}.crt", str(crt))
    stack.compose("cp", f"ca:/tmp/{name}.key", str(key))
    chain = stack.compose("exec", "-T", "ca", "cat", "/home/step/certs/intermediate_ca.crt").stdout
    path = stack.work / f"{name}.pem"
    path.write_text(key.read_text() + crt.read_text() + chain)
    return str(path)


def test_an_expired_certificate_from_the_project_ca_is_refused_at_the_handshake(stack: Stack):
    pi = stack.enroll("rp-expired")
    now = datetime.now(UTC)
    # Control: the same forgery with a valid period chains to the CA, so it reaches Ingest and is refused there
    # for not being registered. The only difference to the expired one below is the validity.
    valid = forge(stack, "valid", pi.reporter, now - timedelta(hours=1), now + timedelta(hours=1))
    unregistered = send(stack, pi, "forged-valid", identity=valid)
    assert (unregistered.status, unregistered.body["reason"]) == (403, "certificate_unknown")

    expired = forge(stack, "expired", pi.reporter, now - timedelta(days=3), now - timedelta(days=2))
    with pytest.raises(OSError):
        send(stack, pi, "forged-expired", identity=expired)
    assert "forged-expired" not in stack.stored_batches()


def test_headers_a_client_sends_are_replaced_by_the_gateway(stack: Stack):
    attacker, victim = stack.enroll("rp-attacker"), stack.enroll("rp-victim")
    forged = {"X-Amzn-Mtls-Clientcert-Serial-Number": victim.serial, "X-Amzn-Mtls-Clientcert-Subject": f"CN={victim.reporter}"}

    reply = stack.send(attacker.identity, victim.device, victim.deployment, "forged-headers", headers=forged)
    assert (reply.status, reply.body["reason"]) == (403, "not_assigned")  # still judged as the attacker
    assert "forged-headers" not in stack.stored_batches()
    assert send(stack, victim, "genuine").status == 200


def test_each_listener_serves_only_its_own_paths(stack: Stack):
    pi = stack.enroll("rp-paths")
    cases = [
        (stack.provision_url + "/v1/telemetry/batches", None),  # the pairing listener does not forward telemetry
        (stack.provision_url + "/v1/heartbeat", None),  # nor heartbeats
        (stack.device_url + "/v1/provision", pi.identity),  # nor does the device listener pair
        (stack.device_url + "/healthz", pi.identity),
        (stack.query_url + "/v1/telemetry/batches", None),  # the query listener forwards /api/ only
    ]
    for url, identity in cases:
        with pytest.raises(urllib.error.HTTPError) as caught:
            ctx = tls_context(identity, str(stack.root_ca)) if identity else tls_context(None, str(stack.root_ca))
            urllib.request.urlopen(urllib.request.Request(url, data=b"{}", method="POST"), context=ctx, timeout=20)
        assert caught.value.code == 404, url


def test_a_renewed_certificate_works_while_the_old_one_still_does(stack: Stack):
    pi = stack.enroll("rp-renew")
    csr, key = make_csr(pi.reporter)
    request = urllib.request.Request(
        stack.device_url + "/v1/certificates/renew", data=json.dumps({"csr": csr}).encode(), method="POST", headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(request, context=tls_context(pi.identity, str(stack.root_ca)), timeout=20) as reply:
        renewed = json.loads(reply.read())
    assert renewed["serial"] != pi.serial
    new = stack.identity("rp-renew-new", key, renewed["certificate"], renewed["chain"])

    assert send(stack, pi, "renew-new", identity=new).status == 200
    assert send(stack, pi, "renew-old").status == 200


def test_revoking_a_reporter_stops_its_uploads_within_sixty_seconds(stack: Stack):
    pi = stack.enroll("rp-revoke")
    assert send(stack, pi, "before-revocation").status == 200  # the registry answer is now cached

    registry.disable_reporter(stack.control, pi.reporter)
    started = time.monotonic()
    attempt = 0
    while True:
        attempt += 1
        reply = send(stack, pi, f"after-revocation-{attempt}")
        elapsed = time.monotonic() - started
        if reply.status != 200:
            break
        assert elapsed < REVOCATION_LIMIT_S + 5, "still accepted after the cache time"
        time.sleep(2)
    assert (reply.status, reply.body["reason"]) == (403, "reporter_not_active")
    assert elapsed <= REVOCATION_LIMIT_S + 2
    print(f"revocation took effect after {elapsed:.1f} s")


def test_the_query_api_answers_through_the_gateway_with_a_tenant_token(stack: Stack):
    pi = stack.enroll("rp-query")
    assert send(stack, pi, "query-1").status == 200
    _, token = registry.create_query_token(stack.control, "t1", "stack", datetime.now(UTC))
    url = f"{stack.query_url}/api/devices/{pi.device}/timeline?deployment_id={pi.deployment}"
    context = tls_context(None, str(stack.root_ca))  # TLS only: no client certificate on this listener

    with urllib.request.urlopen(urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"}), context=context, timeout=20) as reply:
        assert reply.status == 200
        body = json.loads(reply.read())
    temp = next(series for series in body["series"] if series["metric_id"] == "temp_c")
    assert len(temp["points"]) == 3

    with pytest.raises(urllib.error.HTTPError) as caught:
        urllib.request.urlopen(urllib.request.Request(url), context=context, timeout=20)
    assert caught.value.code == 401


def grafana(stack: Stack, path: str, body: dict | None = None) -> tuple[int, dict]:
    login = base64.b64encode(f"admin:{GRAFANA_PASSWORD}".encode()).decode()
    request = urllib.request.Request(
        stack.grafana_url + path, data=None if body is None else json.dumps(body).encode(), method="GET" if body is None else "POST",
        headers={"Authorization": f"Basic {login}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as reply:
            return reply.status, json.loads(reply.read())
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read() or b"{}")


def dashboard_queries(dashboard: dict) -> list[tuple[str, str, str, str]]:
    """Every SQL statement a dashboard runs, as (where, datasource uid, format, sql): panel targets, annotations, variables."""
    found = []
    for panel in dashboard["panels"]:
        for target in panel.get("targets", []):
            found.append((f"panel {panel['title']}", target["datasource"]["uid"], target.get("format", "table"), target["rawSql"]))
    for annotation in dashboard["annotations"]["list"]:
        target = annotation["target"]
        found.append((f"annotation {annotation['name']}", annotation["datasource"]["uid"], target.get("format", "table"), target["rawSql"]))
    for variable in dashboard["templating"]["list"]:
        if variable["type"] == "query":
            query = variable["query"]
            found.append((f"variable {variable['name']}", variable["datasource"]["uid"], "table", query if isinstance(query, str) else query["rawSql"]))
    return found


def wait_for_grafana(stack: Stack) -> None:
    deadline = time.monotonic() + 90
    while True:
        try:
            if grafana(stack, "/api/health")[0] == 200:
                break
        except OSError:
            pass
        assert time.monotonic() < deadline, "grafana did not become healthy"
        time.sleep(2)
    for uid in ("telemetry", "control"):
        status, health = grafana(stack, f"/api/datasources/uid/{uid}/health")
        assert (status, health.get("status")) == (200, "OK"), health


def dashboard(stack: Stack, uid: str) -> dict:
    status, document = grafana(stack, f"/api/dashboards/uid/{uid}")
    assert status == 200, document
    return document["dashboard"]


def expand(sql: str, *, deployment: str, device: str, interval: str = "1m", metric: str = "temp_c", time_basis: str = "edge_received", participant: str = "", uno: str = "") -> str:
    """The dashboard variables of one query filled in; Grafana expands the `$__time*` macros itself."""
    for variable, value in {
        "${deployment:sqlstring}": f"'{deployment}'", "${device:sqlstring}": f"'{device}'", "${time_basis:sqlstring}": f"'{time_basis}'",
        "${metric:sqlstring}": f"'{metric}'", "${participant:sqlstring}": f"'{participant}'", "${uno:sqlstring}": f"'{uno}'", "$__interval": interval,
    }.items():
        sql = sql.replace(variable, value)
    return sql


def run_sql(stack: Stack, datasource: str, fmt: str, sql: str, start_ms: int, end_ms: int) -> dict[str, list]:
    """Run one statement through Grafana's query API; the result as column name -> values."""
    status, reply = grafana(
        stack, "/api/ds/query",
        {"from": str(start_ms), "to": str(end_ms), "queries": [
            {"refId": "A", "datasource": {"uid": datasource}, "rawSql": sql, "rawQuery": True, "format": fmt, "intervalMs": 60000, "maxDataPoints": 1200}
        ]},
    )
    assert status == 200 and "error" not in reply["results"]["A"], reply
    columns: dict[str, list] = {}
    for frame in reply["results"]["A"].get("frames", []):
        for field, values in zip(frame["schema"]["fields"], frame["data"]["values"], strict=True):
            columns.setdefault(field["name"], []).extend(values)
    return columns


def run_panel(stack: Stack, document: dict, title: str, start_ms: int, end_ms: int, **variables: str) -> dict[str, list]:
    (panel,) = [p for p in document["panels"] if p.get("title") == title]
    (target,) = panel["targets"]
    sql = expand(target["rawSql"], **({"deployment": "", "device": ""} | variables))
    return run_sql(stack, target["datasource"]["uid"], target.get("format", "table"), sql, start_ms, end_ms)


def test_grafana_dashboards_query_both_stores_without_errors(stack: Stack):
    wait_for_grafana(stack)
    pi = stack.enroll("rp-grafana")
    assert send(stack, pi, "grafana-1").status == 200
    now_ms = int(time.time() * 1000)
    temp_averages = []
    for uid in ("telehealth-overview", "telehealth-device", "telehealth-database", "telehealth-metrics", "telehealth-garmin"):
        queries = dashboard_queries(dashboard(stack, uid))
        assert queries, uid
        for where, datasource, fmt, sql in queries:
            sql = expand(sql, deployment=pi.deployment, device=pi.device, uno=pi.device)
            unexpanded = sql.replace("$__timeFilter(", "").replace("$__timeGroupAlias(", "").replace("$__timeFrom()", "").replace("$__timeTo()", "")
            assert "$" not in unexpanded, f"{where}: unexpanded variable in {sql}"
            result = run_sql(stack, datasource, fmt, sql, now_ms - 3_600_000, now_ms)
            if where == "panel ${metric:text}":
                temp_averages = [v for v in result["平均"] if v is not None]
    assert temp_averages, "the temperature panel's query returned no average"
    metrics = run_panel(stack, dashboard(stack, "telehealth-metrics"), "溫度 (°C)", now_ms - 3_600_000, now_ms, deployment=pi.deployment, device=pi.device)
    assert [v for v in metrics["temp_c"] if v is not None], "the six-metrics dashboard's temperature panel returned no value"


# Samples a Pi sent late, recorded by a UNO that moved between two deployments. All of them were taken days ago
# and received just now, so a panel that filters on sample time (timeline_at) cannot see them in an hour-long range.
LATE_SAMPLE_METRICS = 6  # make_sample reports six metrics per sample
LATE_POINTS = LATE_SAMPLE_METRICS * 7  # four samples in the first deployment, three in the second


def late_records(now: datetime) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    """The backlog of the first deployment (one stream, seq 0 to 3, one sample without a temperature) and of the
    second (stream s1 seq 100 and 101, stream s2 seq 0). The record keys of the two never meet."""
    def sample(stream: str, seq: int, taken: datetime, **kwargs) -> dict[str, object]:
        return make_sample(stream, seq, taken + timedelta(seconds=5 * seq), **kwargs)

    first = [sample("s1", seq, now - timedelta(days=4), temp_c=None if seq == 1 else 28.0) for seq in range(4)]
    second = [sample(stream, seq, now - timedelta(days=2)) for stream, seq in (("s1", 100), ("s1", 101), ("s2", 0))]
    return first, second


def send_late_backlog(stack: Stack, reporter: str) -> tuple[str, str, str]:
    """Pair a Pi for a UNO that moved between deployments and deliver its backlog of both; (device, first, second)."""
    device, first, second = stack.seed_two_deployments(reporter)
    pi = stack.pair_identity(reporter, device, first)
    in_first, in_second = late_records(datetime.now(UTC))
    assert stack.send_records(pi.identity, device, first, f"{reporter}-first", in_first).status == 200
    assert stack.send_records(pi.identity, device, second, f"{reporter}-second", in_second).status == 200
    return device, first, second


def ingest_panels(stack: Stack, document: dict, device: str, start_ms: int, end_ms: int) -> dict[str, float]:
    """The numbers the database dashboard shows about what the cloud received from one UNO between two instants."""
    def one(title: str, column: str) -> list:
        return run_panel(stack, document, title, start_ms, end_ms, uno=device).get(column, [])

    return {
        "points": one("區間內收件的點數", "點數")[0],
        "devices": one("區間內有收件的 UNO", "UNO")[0],
        "ratio": one("無效與缺測的比例", "比例")[0] or 0.0,
        "bucketed": sum(v for v in one("每個時間桶收件的點數", device) if v),  # one series per UNO, named after it
        "max_latency": max((v for v in one("送達延遲（Pi 收到樣本到雲端收件）", "最大") if v is not None), default=0.0),
    }


def test_ingest_panels_count_a_late_backfill_when_the_cloud_received_it(stack: Stack):
    wait_for_grafana(stack)
    database = dashboard(stack, "telehealth-database")
    # The range opens on the next whole second (Grafana's time macros cut to seconds) and the Pi is paired after it, so
    # the only telemetry received inside it is this test's backlog, whatever other tests stored before.
    start_ms = (int(time.time()) + 1) * 1000
    time.sleep(max(0.0, start_ms / 1000 - time.time()))

    device, _, _ = send_late_backlog(stack, "rp-late")

    end_ms = int(time.time() * 1000) + 5_000  # leave room for the batch just received
    received = ingest_panels(stack, database, device, start_ms, end_ms)
    assert received["points"] == LATE_POINTS
    assert received["bucketed"] == LATE_POINTS
    assert received["devices"] == 1
    assert received["max_latency"] >= 3 * 86400  # the first deployment's backlog was taken four days before it arrived
    # One point of 42 (the missing temperature), and the panel agrees with a count by receipt time.
    assert received["ratio"] == pytest.approx(1 / LATE_POINTS)
    with psycopg.connect(stack.telemetry_url) as conn:
        (expected,) = conn.execute(
            "SELECT count(*) FILTER (WHERE quality <> 'valid')::float / count(*) FROM telemetry_point"
            " WHERE received_at BETWEEN to_timestamp(%s) AND to_timestamp(%s)", (start_ms // 1000, end_ms // 1000)
        ).fetchone()
    assert received["ratio"] == pytest.approx(expected)


def test_the_watermark_table_has_one_row_per_device_and_deployment(stack: Stack):
    wait_for_grafana(stack)
    device, first, second = send_late_backlog(stack, "rp-moved")
    now = datetime.now(UTC)

    now_ms = int(time.time() * 1000)
    table = run_panel(stack, dashboard(stack, "telehealth-database"), "各 UNO 收件狀況", now_ms - 3_600_000, now_ms)
    rows = [
        (deployment, streams, samples)
        for uno, deployment, streams, samples in zip(table["UNO"], table["部署"], table["stream 數"], table["累計樣本數"], strict=True)
        if uno == device
    ]
    # One row per deployment with its own counts: grouping the watermark by device alone would give both rows 3 streams and 7 samples.
    assert sorted(rows) == [(first, 1, 4), (second, 2, 3)]

    # The device dashboard is history by sample time, so the same samples show up where they were taken, per deployment.
    # Two hours around them: up to six hours the panel reads the samples, not the rollup a background job fills later.
    history = dashboard(stack, "telehealth-device")
    for deployment, samples, taken in ((first, 4, now - timedelta(days=4)), (second, 3, now - timedelta(days=2))):
        window = (int((taken + offset).timestamp() * 1000) for offset in (-timedelta(hours=1), timedelta(hours=1)))
        counted = run_panel(stack, history, "每個時間桶的樣本數", *window, deployment=deployment, device=device, interval="1h")
        assert sum(v for v in counted["樣本數"] if v) == samples, deployment
