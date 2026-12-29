"""The Query API against a real TimescaleDB (TELEHEALTH_TEST_DATABASE_URL): data goes in through ingest."""

from __future__ import annotations

import base64
import json
import re
import threading
from collections.abc import Callable, Iterator
from contextlib import ExitStack
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb

from telehealth_cloud import query, registry
from telehealth_cloud.admission import TOKEN_LENGTH, Admission, FailureBudget, Throttled, client_source
from telehealth_cloud.app import create_app
from telehealth_cloud.cli import main
from telehealth_cloud.config import Settings
from telehealth_cloud.fake_pi import make_batch, make_event, make_sample
from telehealth_cloud.query import iso
from telehealth_cloud.query_app import create_query_app

from .conftest import REPORTER, identity_headers

T0 = datetime(2026, 12, 8, 6, 0, 0, tzinfo=UTC)  # on a minute boundary, so one-minute buckets line up
NOW = T0 + timedelta(hours=1)
INGEST = "/v1/telemetry/batches"
CONTEXT = ("0.5.1", "dht22-ldr-gp2y-mq7-max4466-r5")
TIMELINE = "/api/devices/uno-1/timeline"


@pytest.fixture
def settings(database_url: str, control_database_url: str) -> Settings:
    return Settings(database_url=database_url, control_database_url=control_database_url, retry_after_s=3)


@pytest.fixture
def ingest(settings: Settings, db: psycopg.Connection, control: psycopg.Connection) -> Iterator[Callable[[str, list[dict]], None]]:
    with TestClient(create_app(settings, clock=lambda: NOW), headers=identity_headers()) as client:

        def post(batch_id: str, records: list[dict], device: str = "uno-1", deployment: str = "dep-1") -> None:
            body = make_batch(device, deployment, batch_id, NOW - timedelta(minutes=1), records)
            assert client.post(INGEST, content=body).status_code == 200

        yield post


@pytest.fixture
def token(control: psycopg.Connection) -> str:
    return registry.create_query_token(control, "t1", "test", NOW)[1]


@pytest.fixture
def query_client(settings: Settings, control: psycopg.Connection, token: str) -> Iterator[Callable[..., TestClient]]:
    """`query_client(now)` is a client whose clock reads `now`, authorised as tenant t1 unless told otherwise."""
    with ExitStack() as stack:

        def build(now: datetime = NOW, bearer: str | None = token) -> TestClient:
            headers = {"Authorization": f"Bearer {bearer}"} if bearer else {}
            return stack.enter_context(TestClient(create_query_app(settings, clock=lambda: now), headers=headers))

        yield build


@pytest.fixture
def client(query_client: Callable[..., TestClient]) -> TestClient:
    return query_client()


def samples_between(seqs: range, **metrics: object) -> list[dict]:
    return [make_sample("s1", seq, T0 + timedelta(seconds=5 * seq), **metrics) for seq in seqs]


def test_a_request_needs_a_live_token_of_the_tenant_that_owns_the_deployment(
    query_client: Callable[..., TestClient], control: psycopg.Connection, token: str
):
    anonymous = query_client(bearer=None).get(TIMELINE, params={"deployment_id": "dep-1"})
    assert anonymous.status_code == 401
    assert anonymous.json()["reason"] == "token_required"
    assert anonymous.headers["www-authenticate"] == "Bearer"

    control.execute("INSERT INTO tenant VALUES ('t2', 'Tenant two')")
    other_tenant = registry.create_query_token(control, "t2", "other", NOW)[1]
    reply = query_client(bearer=other_tenant).get(TIMELINE, params={"deployment_id": "dep-1"})
    assert (reply.status_code, reply.json()["reason"]) == (404, "deployment_not_found")

    running = query_client()  # the same app before and after the revocation: it must not remember the token
    ok = running.get(TIMELINE, params={"deployment_id": "dep-1"})
    assert ok.status_code == 200
    assert ok.headers["cache-control"] == "no-store"

    token_id = control.execute("SELECT token_id FROM query_token WHERE tenant_id = 't1'").fetchone()[0]
    registry.revoke_query_token(control, token_id, NOW)
    revoked = running.get(TIMELINE, params={"deployment_id": "dep-1"})
    assert (revoked.status_code, revoked.json()["reason"]) == (401, "token_invalid")
    assert revoked.headers["www-authenticate"] == "Bearer"


def test_a_token_stops_working_when_it_expires_without_anyone_revoking_it(
    query_client: Callable[..., TestClient], control: psycopg.Connection
):
    ttl = timedelta(days=1)
    expiring = registry.create_query_token(control, "t1", "short", NOW, ttl)[1]

    before = query_client(NOW + ttl - timedelta(seconds=1), expiring).get("/api/metrics")
    after = query_client(NOW + ttl, expiring).get("/api/metrics")

    assert before.status_code == 200
    assert (after.status_code, after.json()["reason"]) == (401, "token_invalid")


def test_a_few_points_come_back_raw_with_missing_and_zero_readings_kept(client: TestClient, ingest):
    ingest("b1", [*samples_between(range(12)), *samples_between(range(12, 13), temp_c=None, light_raw=0)])

    reply = client.get(TIMELINE, params={"deployment_id": "dep-1"})
    assert reply.status_code == 200
    body = reply.json()
    assert (body["resolution"], body["bucket_width_s"], body["time_basis"]) == ("raw", None, "edge_received")
    assert [s["metric_id"] for s in body["series"]] == ["co_raw", "dust_raw", "light_raw", "rh_pct", "sound_raw", "temp_c"]
    by_metric = {s["metric_id"]: s["points"] for s in body["series"]}
    assert all(len(points) == 13 for points in by_metric.values())
    last_temp = by_metric["temp_c"][-1]
    assert (last_temp["value"], last_temp["quality"], last_temp["error_code"]) == (None, "missing", "SENSOR_TIMEOUT")
    last_light = by_metric["light_raw"][-1]
    assert (last_light["value"], last_light["quality"]) == (0.0, "valid")  # zero is a reading, not a gap


def test_many_points_come_back_as_minute_buckets_with_gaps_left_empty(client: TestClient, ingest):
    # 25 minutes at 5 s; every sample of minute 3 has no temperature; minute 10 (seqs 120 to 131) has no samples at all.
    records = [
        make_sample("s1", seq, T0 + timedelta(seconds=5 * seq), temp_c=None if 36 <= seq < 48 else 20.0 + seq / 100)
        for seq in range(300)
        if not 120 <= seq < 132
    ]
    ingest("b1", records)

    reply = client.get(
        TIMELINE,
        params={"deployment_id": "dep-1", "from": iso(T0), "to": iso(T0 + timedelta(minutes=30)), "max_points": 100},
    )
    body = reply.json()
    assert (body["resolution"], body["bucket_width_s"]) == ("bucket", 60)
    assert all(len(series["points"]) <= 100 for series in body["series"])
    temp = {p["t"]: p for p in next(s for s in body["series"] if s["metric_id"] == "temp_c")["points"]}
    assert len(temp) == 24  # minutes 0 to 24, minute 10 absent
    minute = lambda n: iso(T0 + timedelta(minutes=n))  # noqa: E731
    assert minute(10) not in temp
    assert (temp[minute(3)]["avg"], temp[minute(3)]["valid_count"], temp[minute(3)]["sample_count"]) == (None, 0, 12)
    first = temp[minute(0)]
    assert (first["valid_count"], first["sample_count"]) == (12, 12)
    assert (first["min"], first["max"], first["avg"]) == pytest.approx((20.0, 20.11, 20.055))


def test_a_request_the_service_cannot_answer_says_what_to_change(client: TestClient):
    window = client.get(TIMELINE, params={"deployment_id": "dep-1", "from": iso(NOW - timedelta(days=32)), "to": iso(NOW)})
    assert (window.status_code, window.json()["reason"]) == (422, "invalid_window")
    naive = client.get(TIMELINE, params={"deployment_id": "dep-1", "from": "2026-12-08T06:00:00"})
    assert (naive.status_code, naive.json()["reason"]) == (422, "invalid_parameter")
    assert "UTC offset" in naive.json()["detail"]
    unknown = client.get(TIMELINE, params={"deployment_id": "dep-1", "metrics": "temp_c,lux"})
    assert (unknown.status_code, unknown.json()["reason"]) == (422, "unknown_metric")
    bad_id = client.get("/api/devices/uno%201/timeline", params={"deployment_id": "dep-1"})
    assert (bad_id.status_code, bad_id.json()["reason"]) == (422, "invalid_parameter")
    too_early = client.get(TIMELINE, params={"deployment_id": "dep-1", "to": "0001-01-01T00:00:00+14:00"})
    assert (too_early.status_code, too_early.json()["reason"]) == (422, "invalid_parameter")


def forged_cursor(**changes: object) -> str:
    payload = {"v": 1, "d": "uno-1", "p": "dep-1", "b": "edge_received", "f": iso(T0), "u": iso(NOW), "k": [iso(T0), "s1", 1]} | changes
    return base64.urlsafe_b64encode(json.dumps(payload).encode()).rstrip(b"=").decode()


def test_a_cursor_cannot_carry_a_key_ingest_could_not_have_stored(client: TestClient):
    samples = "/api/devices/uno-1/samples"
    assert client.get(samples, params={"deployment_id": "dep-1", "cursor": forged_cursor()}).status_code == 200  # the control: well formed
    for key in ([iso(T0), "s1\u0000x", 1], [iso(T0), "s1", 2**63], [iso(T0), "s1", -1], ["0001-01-01T00:00:00+14:00", "s1", 1]):
        reply = client.get(samples, params={"deployment_id": "dep-1", "cursor": forged_cursor(k=key)})
        assert (reply.status_code, reply.json()["reason"]) == (422, "invalid_cursor"), key


def test_the_query_api_opens_both_stores_read_only(client: TestClient):
    for pool, statement in ((client.app.state.telemetry, "DELETE FROM metric_catalog"), (client.app.state.control, "DELETE FROM deployment")):
        with pool.connection() as conn, pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
            conn.execute(statement)


def test_samples_page_newest_first_and_a_cursor_stays_with_its_device_and_deployment(client: TestClient, ingest):
    ingest("b1", samples_between(range(12)))

    seen: list[tuple[str, str, int]] = []
    sizes: list[int] = []
    cursor = None
    while True:
        params = {"deployment_id": "dep-1", "limit": 5, **({"cursor": cursor} if cursor else {})}
        body = client.get("/api/devices/uno-1/samples", params=params).json()
        sizes.append(len(body["samples"]))
        for sample in body["samples"]:
            assert sorted(sample["metrics"]) == ["co_raw", "dust_raw", "light_raw", "rh_pct", "sound_raw", "temp_c"]
            assert (sample["firmware_version"], sample["sensor_revision"]) == CONTEXT
            seen.append((sample["timeline_at"], sample["stream_id"], sample["seq"]))
        cursor = body["next_cursor"]
        if sizes[-1] == 5 and len(sizes) == 2:
            second_page_cursor = cursor
        if cursor is None:
            break
    assert sizes == [5, 5, 2]
    assert seen == sorted(seen, reverse=True)
    assert [key[2] for key in seen] == list(range(11, -1, -1))

    mismatch = client.get(
        "/api/devices/uno-1/samples", params={"deployment_id": "dep-2", "limit": 5, "cursor": second_page_cursor}
    )
    assert (mismatch.status_code, mismatch.json()["reason"]) == (422, "cursor_mismatch")
    other_window = client.get(
        "/api/devices/uno-1/samples",
        params={"deployment_id": "dep-1", "cursor": second_page_cursor, "to": iso(NOW - timedelta(minutes=1))},
    )
    assert other_window.json()["reason"] == "cursor_mismatch"
    garbage = client.get("/api/devices/uno-1/samples", params={"deployment_id": "dep-1", "cursor": "%%%"})
    assert (garbage.status_code, garbage.json()["reason"]) == (422, "invalid_cursor")


def test_events_page_newest_first(client: TestClient, ingest):
    ingest(
        "b1",
        [
            make_event(f"e{n}", "usb_detached", "s1", T0 + timedelta(minutes=n)) for n in range(3)
        ]
        + samples_between(range(2)),
    )

    first = client.get("/api/devices/uno-1/events", params={"deployment_id": "dep-1", "limit": 2}).json()
    assert [e["event_id"] for e in first["events"]] == ["e2", "e1"]
    assert first["events"][0]["event_type"] == "usb_detached"
    second = client.get(
        "/api/devices/uno-1/events", params={"deployment_id": "dep-1", "limit": 2, "cursor": first["next_cursor"]}
    ).json()
    assert [e["event_id"] for e in second["events"]] == ["e0"]
    assert second["next_cursor"] is None
    times = [e["timeline_at"] for e in first["events"] + second["events"]]
    assert times == sorted(times, reverse=True)


def test_the_overview_shows_presence_gone_stale_and_revalidates_with_its_etag(
    query_client: Callable[..., TestClient], control: psycopg.Connection, ingest
):
    seen = NOW - timedelta(seconds=30)
    control.execute(
        "INSERT INTO device_presence (reporter_id, last_seen_at, sent_at, clock_synced, devices, pending_batches,"
        " desired_config_version, heartbeat_period_s, edge_version) VALUES (%s, %s, %s, true, %s, 0, 'edge-default-v1', 60, 'e1')",
        (
            REPORTER, seen, seen,
            Jsonb([{
                "device_id": "uno-1", "deployment_id": "dep-1", "link_state": "attached", "observed_at": iso(seen),
                "last_received_at": iso(seen), "firmware_version": CONTEXT[0], "sensor_revision": CONTEXT[1],
            }]),
        ),
    )
    ingest("b1", samples_between(range(3)))

    reply = query_client().get("/api/overview")
    body = reply.json()
    assert reply.headers["cache-control"] == "no-cache"
    pi = body["reporters"][0]
    assert (pi["reporter_id"], pi["presence"], pi["pending_batches"]) == (REPORTER, "online", 0)
    deployments = {d["deployment_id"]: d for d in body["deployments"]}
    assert set(deployments) == {"dep-1", "dep-2", "install-042"}
    assert deployments["dep-2"]["devices"] == []
    uno = deployments["dep-1"]["devices"][0]
    assert (uno["device_id"], uno["reporter_id"], uno["link_state"]) == ("uno-1", REPORTER, "attached")
    assert len(uno["latest"]) == 6
    assert deployments["install-042"]["devices"][0]["link_state"] == "unknown"  # no report for uno-018

    later = query_client(NOW + timedelta(seconds=200)).get("/api/overview").json()
    assert later["reporters"][0]["presence"] == "stale"
    assert later["deployments"][0]["devices"][0]["link_state"] == "unknown"

    etag = reply.headers["etag"]
    same = query_client().get("/api/overview", headers={"If-None-Match": etag})
    assert (same.status_code, same.content) == (304, b"")
    ingest("b2", samples_between(range(3, 6)))
    changed = query_client().get("/api/overview", headers={"If-None-Match": etag})
    assert changed.status_code == 200
    assert changed.headers["etag"] != etag


def test_the_query_token_is_shown_once_and_only_its_hash_is_stored(
    control_database_url: str, control: psycopg.Connection, capsys: pytest.CaptureFixture[str]
):
    def admin(*args: str) -> int:
        return main(["--control-database-url", control_database_url, "admin", *args])

    assert admin("issue-query-token", "t1", "--label", "reporting client") == 0
    output = capsys.readouterr().out
    token_id = int(re.search(r"token_id: (\d+)", output).group(1))
    token = re.search(r"query_token: (\S+)", output).group(1)
    stored_hash, tenant = control.execute("SELECT token_hash, tenant_id FROM query_token WHERE token_id = %s", (token_id,)).fetchone()
    assert (stored_hash, tenant) == (registry.hash_token(token), "t1")

    assert admin("revoke-query-token", str(token_id)) == 0
    assert admin("revoke-query-token", str(token_id)) == 1  # already revoked
    assert admin("issue-query-token", "nobody", "--label", "x") == 1  # unknown tenant


# --- admission: who may spend the control-store connections and the worker threads ------------------------------


class FakeMonotonic:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class LookupCounter:
    """Stands in for `query.tenant_for_token` and counts what reaches the control store."""

    def __init__(self, real: Callable[..., str | None]) -> None:
        self.real = real
        self.calls = 0

    def __call__(self, control: object, token: str, now: datetime) -> str | None:
        self.calls += 1
        return self.real(control, token, now)


@pytest.fixture
def lookups(monkeypatch: pytest.MonkeyPatch) -> LookupCounter:
    counter = LookupCounter(query.tenant_for_token)
    monkeypatch.setattr(query, "tenant_for_token", counter)
    return counter


@pytest.fixture
def app_with(settings: Settings, control: psycopg.Connection) -> Iterator[Callable[..., TestClient]]:
    """`app_with(clock, **settings)` is a client of an app with those settings changed; it sends no credentials."""
    with ExitStack() as stack:

        def build(monotonic: Callable[[], float] | None = None, **changes: object) -> TestClient:
            app = create_query_app(replace(settings, **changes), clock=lambda: NOW, monotonic=monotonic or FakeMonotonic())
            return stack.enter_context(TestClient(app))

        yield build


def bearer(token: str, source: str = "198.51.100.1") -> dict[str, str]:
    """A request from `source` as the one trusted proxy hop would have reported it."""
    return {"Authorization": f"Bearer {token}", "X-Forwarded-For": source}


def made_up_token(n: int) -> str:
    return f"{n:0{TOKEN_LENGTH}d}"  # the right shape, never issued


def test_wrong_tokens_from_one_source_stop_reaching_the_store_and_leave_other_sources_alone(
    app_with: Callable[..., TestClient], lookups: LookupCounter, token: str
):
    monotonic = FakeMonotonic()
    client = app_with(monotonic, query_auth_failures=5, query_auth_window_s=60.0)

    replies = [client.get("/api/metrics", headers=bearer(made_up_token(n), "203.0.113.9")) for n in range(1000)]

    assert [r.status_code for r in replies] == [401] * 5 + [429] * 995
    assert replies[0].json()["reason"] == "token_invalid"
    assert replies[5].json()["reason"] == "too_many_auth_failures"
    assert replies[5].headers["retry-after"] == "60"
    assert lookups.calls == 5  # the other 995 were refused before the database

    monotonic.now += 25
    assert client.get("/api/metrics", headers=bearer(made_up_token(0), "203.0.113.9")).headers["retry-after"] == "35"

    other = client.get("/api/metrics", headers=bearer(token, "203.0.113.10"))
    assert other.status_code == 200
    assert lookups.calls == 6

    # even the flooding source's own correct token waits for the window to end, and then gets in
    assert client.get("/api/metrics", headers=bearer(token, "203.0.113.9")).status_code == 429
    monotonic.now += 35
    assert client.get("/api/metrics", headers=bearer(token, "203.0.113.9")).status_code == 200


def test_a_successful_request_is_not_counted_against_its_source(
    app_with: Callable[..., TestClient], lookups: LookupCounter, token: str
):
    client = app_with(query_auth_failures=2)
    for _ in range(10):
        assert client.get("/api/metrics", headers=bearer(token)).status_code == 200
    assert client.get("/api/metrics", headers=bearer(made_up_token(1))).status_code == 401
    assert client.get("/api/metrics", headers=bearer(token)).status_code == 200


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": ""},
        {"Authorization": "Bearer"},
        {"Authorization": "Bearer "},
        {"Authorization": "Basic dXNlcjpwYXNz"},
        {"Authorization": "Bearer " + "a" * (TOKEN_LENGTH - 1)},
        {"Authorization": "Bearer " + "a" * (TOKEN_LENGTH + 1)},
        {"Authorization": "Bearer " + "a" * (TOKEN_LENGTH - 1) + "+"},
        {"Authorization": "Bearer " + "a" * 100_000},
        {"Authorization": "Bearer " + "a" * 20 + " " + "a" * 22},
    ],
)
def test_a_header_that_cannot_hold_one_of_our_tokens_is_refused_without_the_database(
    app_with: Callable[..., TestClient], lookups: LookupCounter, headers: dict[str, str]
):
    reply = app_with().get("/api/metrics", headers=headers)
    assert reply.status_code == 401
    assert reply.headers["www-authenticate"] == "Bearer"
    assert lookups.calls == 0


def test_the_source_is_the_entry_the_trusted_proxy_appended_not_what_the_client_wrote(
    app_with: Callable[..., TestClient], lookups: LookupCounter
):
    client = app_with(query_auth_failures=3)
    statuses = [
        client.get("/api/metrics", headers={**bearer(made_up_token(n)), "X-Forwarded-For": f"10.0.0.{n}, 198.51.100.1"}).status_code
        for n in range(5)
    ]
    assert statuses == [401, 401, 401, 429, 429]  # whatever the client claims, the proxy saw one peer
    assert lookups.calls == 3


def test_client_source_follows_the_configured_number_of_trusted_hops():
    assert client_source(["203.0.113.7"], "10.0.0.2", 1) == "203.0.113.7"
    assert client_source(["1.2.3.4, 203.0.113.7"], "10.0.0.2", 1) == "203.0.113.7"
    assert client_source(["1.2.3.4", "203.0.113.7"], "10.0.0.2", 1) == "203.0.113.7"  # a second header line
    assert client_source(["203.0.113.7, 10.1.1.1"], "10.0.0.2", 2) == "203.0.113.7"
    assert client_source(["203.0.113.7"], "10.0.0.2", 2) == "10.0.0.2"  # shorter than the chain we trust
    assert client_source(["203.0.113.7"], "10.0.0.2", 0) == "10.0.0.2"  # no proxy: the header is the client's claim
    assert client_source([], "10.0.0.2", 1) == "10.0.0.2"
    assert client_source(["not an address"], "10.0.0.2", 1) == "10.0.0.2"
    assert client_source([], None, 1) == "unknown"
    assert client_source(["::ffff:203.0.113.7"], None, 1) == "203.0.113.7"
    # one prefix is one source
    assert client_source(["2001:db8:1:2::1"], None, 1) == client_source(["2001:db8:1:2:ffff::9"], None, 1)
    assert client_source(["2001:db8:1:2::1"], None, 1) != client_source(["2001:db8:1:3::1"], None, 1)


def test_the_failure_map_never_outgrows_its_cap_and_windows_expire():
    monotonic = FakeMonotonic()
    budget = FailureBudget(max_failures=2, window_s=60.0, max_sources=50, monotonic=monotonic)

    for n in range(5000):
        budget.record(f"source-{n}")
        assert len(budget) <= 50
    assert len(budget) == 50

    monotonic.now += 61
    assert budget.record("late") is False
    assert len(budget) == 1  # everything else was past its window

    assert budget.retry_after("late") is None
    assert budget.record("late") is True
    assert budget.retry_after("late") == 60
    monotonic.now += 60
    assert budget.retry_after("late") is None


def test_each_tenant_has_its_own_share_of_the_workers_and_the_process_has_a_total(settings: Settings):
    admission = Admission(replace(settings, max_inflight=3, query_tenant_inflight=2), FakeMonotonic())
    with admission.working("a"), admission.working("a"):
        with pytest.raises(Throttled) as capped:
            with admission.working("a"):
                pytest.fail("a third request of a tenant at its cap must not run")
        assert capped.value.reason == "tenant_overloaded"

        with admission.working("b"):
            with pytest.raises(Throttled) as full, admission.working("b"):
                pytest.fail("the process total is reached")
            assert full.value.reason == "overloaded"
    with admission.working("a"), admission.working("a"), admission.working("b"):  # every slot came back
        pass
    assert admission._working == {} and admission._working_total == 0  # idle tenants leave nothing behind


def test_wrong_tokens_cannot_take_the_workers_and_one_tenant_cannot_take_them_all(
    app_with: Callable[..., TestClient], control: psycopg.Connection, token: str, monkeypatch: pytest.MonkeyPatch
):
    control.execute("INSERT INTO tenant VALUES ('t2', 'Tenant two')")
    token_b = registry.create_query_token(control, "t2", "other", NOW)[1]
    client = app_with(max_inflight=4, query_tenant_inflight=2, retry_after_s=3)

    entered = threading.Semaphore(0)
    release = threading.Event()

    def blocked_catalog(_telemetry: object) -> list[dict]:
        entered.release()
        assert release.wait(timeout=20)
        return []

    monkeypatch.setattr(query, "metric_catalog", blocked_catalog)
    results: list[int] = []

    def request(bearer_token: str) -> None:
        results.append(client.get("/api/metrics", headers=bearer(bearer_token)).status_code)

    holders = [threading.Thread(target=request, args=(t,)) for t in (token, token, token_b, token_b)]
    try:
        for holder in holders[:2]:
            holder.start()
        for _ in range(2):
            assert entered.acquire(timeout=20)  # tenant 1 now holds the most it may

        over_cap = client.get("/api/metrics", headers=bearer(token))
        assert (over_cap.status_code, over_cap.json()["reason"], over_cap.headers["retry-after"]) == (
            429, "tenant_overloaded", "3",
        )

        for holder in holders[2:]:
            holder.start()
        for _ in range(2):
            assert entered.acquire(timeout=20)  # tenant 2 is served up to its own cap although tenant 1 is at its cap
        assert client.get("/api/metrics", headers=bearer(token_b)).json()["reason"] == "tenant_overloaded"

        # every worker is busy, yet well-formed wrong tokens still get their answer from the lookup pool
        assert client.get("/api/metrics", headers=bearer(made_up_token(1))).status_code == 401
    finally:
        release.set()
        for holder in holders:
            if holder.is_alive():
                holder.join(timeout=20)
    assert sorted(results) == [200] * 4


def test_the_token_lookup_has_a_pool_of_its_own_that_a_flood_cannot_widen(
    app_with: Callable[..., TestClient], token: str, monkeypatch: pytest.MonkeyPatch
):
    client = app_with(query_verify_inflight=1, query_auth_failures=1000)
    entered = threading.Event()
    release = threading.Event()
    real = query.tenant_for_token

    def slow_lookup(control: object, presented: str, now: datetime) -> str | None:
        entered.set()
        assert release.wait(timeout=20)
        return real(control, presented, now)

    monkeypatch.setattr(query, "tenant_for_token", slow_lookup)
    flood = threading.Thread(target=lambda: client.get("/api/metrics", headers=bearer(made_up_token(1), "198.51.100.50")))
    flood.start()
    try:
        assert entered.wait(timeout=20)
        busy = client.get("/api/metrics", headers=bearer(token, "198.51.100.51"))
        assert (busy.status_code, busy.json()["reason"], busy.headers["retry-after"]) == (429, "verification_busy", "3")
        refused = client.get("/api/metrics", headers=bearer(made_up_token(2), "198.51.100.52"))
        assert refused.status_code == 429  # a busy pool is not a failed token: the source keeps its budget
    finally:
        release.set()
        flood.join(timeout=20)
    monkeypatch.setattr(query, "tenant_for_token", real)
    assert client.get("/api/metrics", headers=bearer(token, "198.51.100.51")).status_code == 200
