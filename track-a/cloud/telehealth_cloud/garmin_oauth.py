"""Garmin OAuth2 PKCE client and the token vault (docs/track-a/garmin-design.md, 2.7).

Endpoints and parameters follow Garmin's "OAuth2.0 PKCE Specification" 2.0. The token request sends the
client id and secret in the form, as the specification's parameter list says; its curl example uses a Basic
header instead. [INFERENCE] Both appear in Garmin's own document and this code has not been run against
Garmin's server: if the exchange answers 401, switch to the Basic header in `_token_request`.

Tokens live in Secrets Manager, one secret per Garmin user. Nothing here logs a token, a code or a secret.

Standard library and boto3 only (zipped into the Lambda functions).
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import asdict, dataclass
from typing import Any

from botocore.exceptions import ClientError

from telehealth_cloud.garmin_record import user_prefix

AUTHORIZE_URL = "https://connect.garmin.com/oauth2Confirm"
TOKEN_URL = "https://diauth.garmin.com/di-oauth2-service/oauth/token"
API_BASE = "https://apis.garmin.com/partner-gateway/rest"
TIMEOUT_S = 8.0
# Garmin advises renewing an access token 600 s early.
EXPIRY_MARGIN_S = 600

Send = Callable[[str, str, dict[str, str], bytes | None], tuple[int, bytes]]


class GarminError(Exception):
    """Garmin refused a request or could not be reached. The message carries no token or code."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Client:
    client_id: str
    client_secret: str


@dataclass(frozen=True)
class Tokens:
    access_token: str
    refresh_token: str
    access_expires_at: int
    refresh_expires_at: int

    def access_valid(self, now: float) -> bool:
        return now < self.access_expires_at - EXPIRY_MARGIN_S


def new_verifier() -> str:
    """43 to 128 characters of A-Z a-z 0-9 - _ (RFC 7636): 64 here."""
    return secrets.token_urlsafe(48)


def challenge(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")


def authorize_url(client_id: str, redirect_uri: str, state: str, verifier: str) -> str:
    query = urllib.parse.urlencode(
        {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "state": state,
            "code_challenge": challenge(verifier),
            "code_challenge_method": "S256",
        }
    )
    return f"{AUTHORIZE_URL}?{query}"


def _send(method: str, url: str, headers: dict[str, str], body: bytes | None) -> tuple[int, bytes]:
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_S) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        raise GarminError(f"could not reach Garmin: {type(error).__name__}") from error


# A token Garmin has just issued can be unknown to the Wellness API for a few seconds: its 403 means "the User
# Access Token in the request header is unknown" (Health API, error responses). [INFERENCE] That is what made
# the first authorization of 2026-12-12 fail once and succeed on the second try, so the first calls with a new
# token are tried again after these delays. The code exchange is not repeated: an authorization code is single use.
TOKEN_UNKNOWN_RETRY_DELAYS_S = (1.0, 2.0, 4.0)


class GarminApi:
    def __init__(
        self,
        client: Client,
        send: Send = _send,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._client = client
        self._send = send
        self._clock = clock
        self._sleep = sleep

    def _call(self, method: str, url: str, headers: dict[str, str], body: bytes | None = None) -> Any:
        status, payload = self._send(method, url, headers, body)
        if not 200 <= status < 300:
            raise GarminError(f"{method} {url.split('?')[0]} answered {status}", status)
        if not payload:
            return None
        try:
            return json.loads(payload)
        except ValueError as error:
            raise GarminError(f"{method} {url.split('?')[0]} answered something that is not JSON", status) from error

    def _token_request(self, fields: dict[str, str]) -> Tokens:
        form = urllib.parse.urlencode({**fields, "client_id": self._client.client_id, "client_secret": self._client.client_secret})
        headers = {"content-type": "application/x-www-form-urlencoded", "accept": "application/json"}
        answer = self._call("POST", TOKEN_URL, headers, form.encode("ascii"))
        try:
            now = self._clock()
            return Tokens(
                access_token=answer["access_token"],
                refresh_token=answer["refresh_token"],
                access_expires_at=int(now + int(answer["expires_in"])),
                refresh_expires_at=int(now + int(answer["refresh_token_expires_in"])),
            )
        except (KeyError, TypeError, ValueError) as error:
            raise GarminError("the token answer lacks a field", 200) from error

    def exchange_code(self, code: str, verifier: str, redirect_uri: str) -> Tokens:
        return self._token_request(
            {"grant_type": "authorization_code", "code": code, "code_verifier": verifier, "redirect_uri": redirect_uri}
        )

    def refresh(self, refresh_token: str) -> Tokens:
        """A new pair: Garmin replaces the refresh token with every refresh."""
        return self._token_request({"grant_type": "refresh_token", "refresh_token": refresh_token})

    def _user_call(self, method: str, path: str, access_token: str) -> Any:
        return self._call(method, f"{API_BASE}/{path}", {"authorization": f"Bearer {access_token}", "accept": "application/json"})

    def _fresh_token_get(self, path: str, access_token: str) -> Any:
        for delay in (*TOKEN_UNKNOWN_RETRY_DELAYS_S, None):
            try:
                return self._user_call("GET", path, access_token)
            except GarminError as error:
                if error.status != 403 or delay is None:
                    raise
                self._sleep(delay)

    def user_id(self, access_token: str) -> str:
        answer = self._fresh_token_get("user/id", access_token)
        user = answer.get("userId") if isinstance(answer, dict) else None
        if not isinstance(user, str):
            raise GarminError("the user id answer lacks userId", 200)
        user_prefix(user)  # a malformed ID must not become part of a key or a secret name
        return user

    def permissions(self, access_token: str) -> list[str]:
        answer = self._fresh_token_get("user/permissions", access_token)
        granted = answer.get("permissions") if isinstance(answer, dict) else None
        if not isinstance(granted, list):
            raise GarminError("the permissions answer lacks permissions", 200)
        return [entry for entry in granted if isinstance(entry, str)]

    def delete_registration(self, access_token: str) -> None:
        """Remove the project's registration of this user: they no longer share data with it."""
        self._user_call("DELETE", "user/registration", access_token)


class TokenVault:
    """Secrets Manager secrets named `<prefix>/<garmin user id>`, each holding one Tokens as JSON."""

    def __init__(self, client: Any, prefix: str) -> None:
        self._client = client
        self._prefix = prefix.rstrip("/")

    def _name(self, user_id: str) -> str:
        user_prefix(user_id)
        return f"{self._prefix}/{user_id}"

    def save(self, user_id: str, tokens: Tokens) -> None:
        name, value = self._name(user_id), json.dumps(asdict(tokens))
        try:
            self._client.create_secret(Name=name, SecretString=value)
        except ClientError as error:
            if error.response["Error"]["Code"] != "ResourceExistsException":
                raise
            self._client.put_secret_value(SecretId=name, SecretString=value)

    def load(self, user_id: str) -> Tokens | None:
        try:
            value = self._client.get_secret_value(SecretId=self._name(user_id))["SecretString"]
        except ClientError as error:
            if error.response["Error"]["Code"] == "ResourceNotFoundException":
                return None
            raise
        return Tokens(**json.loads(value))

    def delete(self, user_id: str) -> None:
        """Delete at once: a withdrawn participant's token must not linger for a recovery window."""
        try:
            self._client.delete_secret(SecretId=self._name(user_id), ForceDeleteWithoutRecovery=True)
        except ClientError as error:
            if error.response["Error"]["Code"] != "ResourceNotFoundException":
                raise

    def user_ids(self) -> list[str]:
        ids: list[str] = []
        token: str | None = None
        while True:
            request: dict[str, Any] = {"Filters": [{"Key": "name", "Values": [f"{self._prefix}/"]}]}
            if token:
                request["NextToken"] = token
            page = self._client.list_secrets(**request)
            ids.extend(secret["Name"].rsplit("/", 1)[1] for secret in page["SecretList"])
            token = page.get("NextToken")
            if not token:
                return ids
