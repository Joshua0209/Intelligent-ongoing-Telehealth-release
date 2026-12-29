from __future__ import annotations

import base64
import dataclasses
import hashlib
import json
import logging
import urllib.parse

import boto3
import pytest
from botocore.exceptions import ClientError

from telehealth_cloud.garmin_callback import Services, handle
from telehealth_cloud.garmin_oauth import TOKEN_URL, Client, GarminApi, TokenVault
from telehealth_cloud.garmin_registry import LinkRegistry, hash_code

from .garmin_support import T0, USER, Clock

AUTH_CODE = "test-code"
REDIRECT = "https://api.example/garmin/callback"
ACCESS, REFRESH = "access-token-secret", "refresh-token-secret"


class FakeGarmin:
    """Garmin's token and user endpoints, recording what this project sent."""

    def __init__(self) -> None:
        self.permissions = ["HEALTH_EXPORT", "ACTIVITY_EXPORT"]
        self.token_status = 200
        self.user_id_forbidden = 0  # how many times /user/id answers 403 before it answers
        self.requests: list[tuple[str, str, dict[str, str], bytes | None]] = []

    def __call__(self, method: str, url: str, headers: dict[str, str], body: bytes | None) -> tuple[int, bytes]:
        self.requests.append((method, url, headers, body))
        if url == TOKEN_URL:
            if self.token_status != 200:
                return self.token_status, b'{"error":"invalid_grant"}'
            answer = {"access_token": ACCESS, "refresh_token": REFRESH, "expires_in": 86400, "refresh_token_expires_in": 7775998}
            return 200, json.dumps(answer).encode()
        if url.endswith("/user/id"):
            if self.user_id_forbidden > 0:
                self.user_id_forbidden -= 1
                return 403, b'{"errorMessage":"The User Access Token is unknown"}'
            return 200, json.dumps({"userId": USER}).encode()
        if url.endswith("/user/permissions"):
            return 200, json.dumps({"permissions": self.permissions}).encode()
        if method == "DELETE" and url.endswith("/user/registration"):
            return 204, b""
        return 404, b""

    def deleted_registration(self) -> bool:
        return any(method == "DELETE" for method, *_ in self.requests)


COOKIE = "__Host-garmin_flow"


class Flow:
    def __init__(self, table) -> None:
        self.cookie: str | None = None
        self.clock = Clock(T0)
        self.registry = LinkRegistry(table, clock=self.clock)
        self.garmin = FakeGarmin()
        self.sleeps: list[float] = []
        self.vault = TokenVault(boto3.client("secretsmanager"), "garmin/token")
        self.services = Services(
            registry=self.registry,
            api=GarminApi(Client("client-id", "client-secret"), send=self.garmin, clock=self.clock, sleep=self.sleeps.append),
            vault=self.vault,
            client_id="client-id",
            redirect_uri=REDIRECT,
            privacy_policy_url="https://example.org/privacy",
        )

    def start(self, code: str) -> dict:
        body = urllib.parse.urlencode({"code": code})
        return handle({"routeKey": "POST /garmin/connect", "body": body}, self.services)

    def callback(self, params: dict[str, str] | None, cookie: str | None = "latest") -> dict:
        """Garmin's redirect, from the browser that ran `authorize` last (`cookie="latest"`), or from one without it."""
        event: dict = {"routeKey": "GET /garmin/callback"}
        if params is not None:
            event["queryStringParameters"] = params
        if cookie == "latest":
            cookie = self.cookie
        if cookie:
            event["cookies"] = ["other=1", f"{COOKIE}={cookie}"]
        return handle(event, self.services)

    def authorize(self, code: str) -> dict[str, str]:
        """Run the consent page: the parameters Garmin received, as a dict."""
        response = self.start(code)
        assert response["statusCode"] == 302
        (cookie,) = response["cookies"]
        assert cookie.startswith(f"{COOKIE}=") and {"Secure", "HttpOnly", "SameSite=Lax", "Path=/"} <= set(cookie.split("; "))
        self.cookie = cookie.split(";")[0].split("=", 1)[1]
        return dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(response["headers"]["location"]).query))


@pytest.fixture
def flow(wearable_table) -> Flow:
    return Flow(wearable_table)


def new_code(flow: Flow, participant: str = "p1") -> str:
    return flow.registry.issue_code(participant, "dep-1", 3600)


def test_a_token_garmin_has_just_issued_that_is_not_yet_known_is_tried_again_not_refused(flow: Flow):
    code = new_code(flow)
    params = flow.authorize(code)
    flow.garmin.user_id_forbidden = 2  # "the User Access Token is unknown", as on the first authorization of a new user

    response = flow.callback({"code": AUTH_CODE, "state": params["state"]})

    assert response["statusCode"] == 200
    assert flow.sleeps == [1.0, 2.0]
    assert sum(1 for _, url, *_ in flow.garmin.requests if url == TOKEN_URL) == 1  # the single-use code is exchanged once
    assert flow.registry.open_period(USER) is not None


def test_a_token_that_stays_unknown_is_refused_after_the_retries_and_the_log_names_the_call(flow: Flow, caplog: pytest.LogCaptureFixture):
    params = flow.authorize(new_code(flow))
    flow.garmin.user_id_forbidden = 99

    with caplog.at_level(logging.ERROR):
        response = flow.callback({"code": AUTH_CODE, "state": params["state"]})

    assert response["statusCode"] == 502
    assert flow.sleeps == [1.0, 2.0, 4.0]
    assert "user/id answered 403" in caplog.text and ACCESS not in caplog.text
    assert flow.registry.open_period(USER) is None


def test_the_consent_page_says_what_is_collected_and_asks_for_the_code(flow: Flow):
    response = handle({"routeKey": "GET /garmin/connect"}, flow.services)

    assert response["statusCode"] == 200
    assert "血氧" in response["body"] and 'name="code"' in response["body"]
    assert 'href="https://example.org/privacy"' in response["body"]
    assert "form-action 'self' https://connect.garmin.com" in response["headers"]["content-security-policy"]


def test_a_valid_code_sends_the_browser_to_garmin_with_a_pkce_challenge_and_keeps_the_verifier(flow: Flow):
    code = new_code(flow)

    sent = flow.authorize(code.lower())

    assert (sent["client_id"], sent["redirect_uri"], sent["code_challenge_method"]) == ("client-id", REDIRECT, "S256")
    saved = flow.registry.take_state(sent["state"])
    expected = base64.urlsafe_b64encode(hashlib.sha256(saved.verifier.encode()).digest()).rstrip(b"=").decode()
    assert sent["code_challenge"] == expected and len(saved.verifier) >= 43
    assert saved.code_hash == hash_code(code)
    assert saved.binding == hashlib.sha256(flow.cookie.encode()).hexdigest() and flow.cookie not in json.dumps(sent)
    assert flow.registry.check_code(hash_code(code)) is not None  # only the callback uses it up


@pytest.mark.parametrize("code", ["", "WRONG-CODE-0000"])
def test_a_code_that_is_not_valid_never_reaches_garmin(flow: Flow, code: str):
    response = flow.start(code)

    assert response["statusCode"] == 400 and "location" not in response["headers"]
    assert "登錄碼無效" in response["body"]


def test_authorizing_opens_a_period_for_the_code_and_stores_the_tokens(flow: Flow, caplog: pytest.LogCaptureFixture):
    code = new_code(flow)
    sent = flow.authorize(code)

    with caplog.at_level(logging.DEBUG, logger="telehealth_cloud"):
        response = flow.callback({"code": AUTH_CODE, "state": sent["state"]})

    assert response["statusCode"] == 200
    (period,) = flow.registry.periods(USER)
    assert (period.participant_id, period.deployment_id, period.valid_from, period.is_open) == ("p1", "dep-1", T0, True)
    tokens = flow.vault.load(USER)
    assert (tokens.access_token, tokens.refresh_token) == (ACCESS, REFRESH)
    assert flow.registry.check_code(hash_code(code)) is None  # single use
    form = dict(urllib.parse.parse_qsl(flow.garmin.requests[0][3].decode()))
    assert form["code"] == AUTH_CODE and form["client_secret"] == "client-secret" and form["redirect_uri"] == REDIRECT
    assert form["code_verifier"] and form["grant_type"] == "authorization_code"
    for secret in (AUTH_CODE, ACCESS, REFRESH, sent["state"]):
        assert secret not in response["body"] and secret not in caplog.text


def test_without_the_health_permission_nothing_is_stored_and_garmin_is_told_to_forget_the_user(flow: Flow):
    code = new_code(flow)
    sent = flow.authorize(code)
    flow.garmin.permissions = ["ACTIVITY_EXPORT"]

    response = flow.callback({"code": AUTH_CODE, "state": sent["state"]})

    assert response["statusCode"] == 403
    assert flow.garmin.deleted_registration()
    assert flow.registry.periods(USER) == () and flow.vault.load(USER) is None
    assert flow.registry.check_code(hash_code(code)) is not None  # the participant can try again


def test_a_code_used_up_during_the_consent_is_not_honoured(flow: Flow):
    code = new_code(flow)
    first, second = flow.authorize(code), flow.authorize(code)
    other_user_enrolled = flow.registry.enroll("0f" * 16, hash_code(code))  # the same code, enrolling someone else
    assert other_user_enrolled[1]

    response = flow.callback({"code": AUTH_CODE, "state": second["state"]})

    assert response["statusCode"] == 403
    assert flow.garmin.deleted_registration()
    assert flow.registry.periods(USER) == ()
    assert flow.vault.load(USER) is None  # the token staged for the enrolment is gone again
    assert first["state"] != second["state"]


def test_a_user_already_linked_to_another_participant_is_left_alone(flow: Flow):
    flow.registry.enroll(USER, hash_code(new_code(flow, "p1")))
    sent = flow.authorize(new_code(flow, "p2"))

    response = flow.callback({"code": AUTH_CODE, "state": sent["state"]})

    assert response["statusCode"] == 409
    assert not flow.garmin.deleted_registration()  # that would cut the existing link
    assert [period.participant_id for period in flow.registry.periods(USER)] == ["p1"]
    assert flow.vault.load(USER) is None


def test_a_state_cannot_be_replayed(flow: Flow):
    sent = flow.authorize(new_code(flow))
    assert flow.callback({"code": AUTH_CODE, "state": sent["state"]})["statusCode"] == 200
    requests = len(flow.garmin.requests)

    replay = flow.callback({"code": AUTH_CODE, "state": sent["state"]})

    assert replay["statusCode"] == 400
    assert len(flow.garmin.requests) == requests


@pytest.mark.parametrize("state", ["made-up", "x" * 5000, "a" * 43 + "/../.."])
def test_a_forged_or_malformed_state_is_refused_before_garmin_is_called(flow: Flow, state: str):
    response = flow.callback({"code": AUTH_CODE, "state": state})

    assert response["statusCode"] == 400 and flow.garmin.requests == []


@pytest.mark.parametrize("cookie", [None, "someone-elses-nonce"])
def test_a_consent_link_followed_in_another_browser_links_nobody(flow: Flow, cookie: str | None):
    code = new_code(flow)
    sent = flow.authorize(code)  # the participant sends this link to a friend, who approves it at Garmin

    response = flow.callback({"code": AUTH_CODE, "state": sent["state"]}, cookie=cookie)

    assert response["statusCode"] == 400 and flow.garmin.requests == []
    assert flow.registry.periods(USER) == () and flow.registry.take_state(sent["state"]) is None


def test_the_flow_cookie_is_cleared_whatever_the_outcome(flow: Flow):
    sent = flow.authorize(new_code(flow))

    for response in (flow.callback({"code": AUTH_CODE, "state": sent["state"]}), flow.callback({"error": "access_denied"})):
        assert any(cookie.startswith(f"{COOKIE}=;") and "Max-Age=0" in cookie for cookie in response["cookies"])


def test_no_period_is_opened_when_the_token_cannot_be_stored(flow: Flow):
    code = new_code(flow)
    sent = flow.authorize(code)

    class Down:
        def save(self, user, tokens):
            raise ClientError({"Error": {"Code": "InternalServiceError", "Message": "x"}}, "CreateSecret")

    flow.services = dataclasses.replace(flow.services, vault=Down())
    response = flow.callback({"code": AUTH_CODE, "state": sent["state"]})

    assert response["statusCode"] == 503
    assert flow.registry.periods(USER) == ()  # an open period always has a stored token
    assert flow.registry.check_code(hash_code(code)) is not None  # the participant can start again with the same code


def test_garmin_refusing_the_exchange_stores_nothing(flow: Flow):
    sent = flow.authorize(new_code(flow))
    flow.garmin.token_status = 400

    response = flow.callback({"code": AUTH_CODE, "state": sent["state"]})

    assert response["statusCode"] == 502 and flow.registry.periods(USER) == ()


def test_declining_consent_and_a_bare_visit_are_told_apart(flow: Flow):
    assert flow.callback({"error": "access_denied", "state": "s"})["statusCode"] == 200
    assert flow.callback({"state": "s"})["statusCode"] == 400
    assert flow.callback(None)["statusCode"] == 400


def test_pages_with_the_authorization_code_stay_out_of_caches_and_referers(flow: Flow):
    headers = flow.callback({"code": AUTH_CODE, "state": "s"})["headers"]

    assert headers["cache-control"] == "no-store" and headers["referrer-policy"] == "no-referrer"
