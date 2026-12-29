"""Lambda handler for the Garmin consent page and OAuth2 redirect URL (deploy/garmin).

docs/track-a/garmin-design.md, 2.7. Three routes on one API:

* `GET /garmin/connect`: the consent page. It says what the project collects and asks for the enrolment
  code the study team gave the participant.
* `POST /garmin/connect`: checks the code (without using it), remembers a PKCE verifier under a fresh `state`
  and sends the browser to Garmin's consent screen.
* `GET /garmin/callback`: where Garmin sends the browser back. It exchanges the authorization code for
  tokens, reads the Garmin user ID and permissions, consumes the enrolment code and opens an authorization
  period in one transaction, and stores the tokens in Secrets Manager. A Garmin user who cannot be enrolled
  (no `HEALTH_EXPORT` permission, a code that was used meanwhile) is deregistered at once.

The authorization code, the `state`, the verifier and every token stay out of responses and logs.
Standard library and boto3 only: deploy/garmin zips this module with the others it imports.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import logging
import os
import re
import secrets
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import boto3
from botocore.exceptions import BotoCoreError, ClientError

from telehealth_cloud.garmin_oauth import (
    Client,
    GarminApi,
    GarminError,
    Tokens,
    TokenVault,
    authorize_url,
    new_verifier,
)
from telehealth_cloud.garmin_record import HEALTH_EXPORT
from telehealth_cloud.garmin_registry import AlreadyLinked, CodeRejected, LinkRegistry, RegistryBusy, hash_code

log = logging.getLogger(__name__)
log.setLevel(logging.INFO)  # Lambda's root logger starts at WARNING; the botocore loggers stay there

_AWS_ERRORS = (ClientError, BotoCoreError, RegistryBusy)
_MAX_FORM_BYTES = 2048
# What `secrets.token_urlsafe(32)` makes; anything else is not ours and never reaches the registry.
_STATE = re.compile(r"[A-Za-z0-9_-]{20,64}")
# Binds the authorization to the browser that started it: a consent link forwarded to someone else carries a
# valid `state` but not this cookie, so it cannot link that person's Garmin account to the sender's participant.
_FLOW_COOKIE = "__Host-garmin_flow"
_FLOW_MAX_AGE_S = 900

_HEADERS = {
    "content-type": "text/html; charset=utf-8",
    # The authorization code is in the callback's URL: keep it out of caches and outgoing Referer headers.
    "cache-control": "no-store",
    "referrer-policy": "no-referrer",
    "x-content-type-options": "nosniff",
    # The only thing a page may do is post its form here or follow Garmin's redirect.
    "content-security-policy": "default-src 'none'; form-action 'self' https://connect.garmin.com; base-uri 'none'; frame-ancestors 'none'",
}

_PAGE = """<!doctype html>
<html lang="zh-Hant">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Intelligent Ongoing Telehealth</title>
<h1>{title}</h1>
{body}
</html>
"""

Text = tuple[str, str, str]  # title, 中文, English

DECLINED: Text = (
    "你沒有授權連結",
    "你已在 Garmin Connect 取消授權，本專案不會收到你的 Garmin 資料。",
    "You did not authorize the connection. The project will not receive your Garmin data.",
)
INVALID: Text = (
    "連結無效",
    "這個網址只供 Garmin Connect 授權完成後導回使用。",
    "This address is only used when Garmin Connect redirects you back after authorization.",
)
STATE_UNKNOWN: Text = (
    "授權已逾時或無效",
    "這次授權已逾時，或已經使用過。請從研究團隊給你的連結重新開始。",
    "This authorization has expired or was already used. Please start again from the link the study team gave you.",
)
CONNECTED: Text = (
    "連結完成",
    "你的 Garmin 帳號已連結到研究。之後手錶同步到 Garmin Connect 的資料會傳給本專案。"
    "你可以隨時在 Garmin Connect 的帳號設定中取消連結。",
    "Your Garmin account is connected to the study. Data your watch syncs to Garmin Connect from now on is shared"
    " with the project. You can remove the connection in your Garmin Connect account settings at any time.",
)
PERMISSION_MISSING: Text = (
    "缺少健康資料權限",
    "你沒有在 Garmin Connect 授權健康資料（Health），所以無法加入研究。我們已移除這次連結，沒有保存任何資料。"
    "要加入請重新授權，並勾選健康資料。",
    "You did not allow health data (Health) in Garmin Connect, so the account cannot join the study. The connection"
    " was removed and nothing was stored. To join, authorize again and allow health data.",
)
CODE_REFUSED: Text = (
    "登錄碼無法使用",
    "登錄碼已被使用或已逾期。我們已移除這次連結，沒有保存任何資料。請向研究團隊索取新的登錄碼。",
    "The enrollment code was already used or has expired. The connection was removed and nothing was stored."
    " Please ask the study team for a new code.",
)
ALREADY_LINKED: Text = (
    "這個 Garmin 帳號已連結",
    "這個 Garmin 帳號目前已連結到研究，這次授權沒有改變任何設定。如有疑問請聯絡研究團隊。",
    "This Garmin account is already connected to the study. This authorization changed nothing."
    " Please contact the study team if this is unexpected.",
)
GARMIN_FAILED: Text = (
    "無法與 Garmin 完成連結",
    "Garmin 沒有接受這次授權，沒有保存任何資料。請稍後再試。",
    "Garmin did not accept the authorization and nothing was stored. Please try again later.",
)
TOKEN_NOT_STORED: Text = (
    "連結已建立，但授權資料沒有存好",
    "你的帳號已連結到研究，但系統暫時無法保存授權資料。請聯絡研究團隊取得新的登錄碼，再授權一次。",
    "Your account is connected to the study, but the system could not save the authorization data right now."
    " Please contact the study team for a new enrollment code and authorize once more.",
)
UNAVAILABLE: Text = (
    "暫時無法使用",
    "系統暫時無法完成連結，請稍後從研究團隊給你的連結重新開始。",
    "The system could not complete the connection right now. Please start again later from the link the study team gave you.",
)
BAD_CODE: Text = (
    "登錄碼無效",
    "登錄碼無效或已逾期，請確認後重新輸入，或向研究團隊索取新的登錄碼。",
    "The enrollment code is not valid or has expired. Check it and try again, or ask the study team for a new one.",
)


@dataclass(frozen=True)
class Services:
    registry: LinkRegistry
    api: GarminApi
    vault: TokenVault
    client_id: str
    redirect_uri: str
    privacy_policy_url: str = ""
    new_state: Callable[[], str] = lambda: secrets.token_urlsafe(32)
    new_nonce: Callable[[], str] = lambda: secrets.token_urlsafe(24)
    new_verifier: Callable[[], str] = new_verifier


def _page(status: int, text: Text, extra: str = "") -> dict[str, Any]:
    title, chinese, english = text
    body = f"<p>{html.escape(chinese)}</p>\n<p lang=\"en\">{html.escape(english)}</p>{extra}"
    return {"statusCode": status, "headers": _HEADERS, "body": _PAGE.format(title=html.escape(title), body=body)}


def _form(services: Services, status: int = 200, error: Text | None = None) -> dict[str, Any]:
    policy = ""
    if services.privacy_policy_url:
        policy = f'<p><a href="{html.escape(services.privacy_policy_url, quote=True)}" rel="noreferrer">隱私權政策 Privacy policy</a></p>'
    notice = f'<p role="alert"><strong>{html.escape(error[1])}</strong></p>\n<p lang="en">{html.escape(error[2])}</p>' if error else ""
    body = f"""{notice}
<p>本專案是非商業的大學課程專題，不提供醫療診斷、治療建議或緊急監測。經你同意後，我們透過 Garmin Connect 取得心率（含靜息心率）、步數、壓力、Body Battery、血氧（SpO2）、呼吸、睡眠摘要、心率變異（HRV）、體組成與體重、血壓、皮膚溫度、Health Snapshot、VO2 max 與體適能年齡、睡眠呼吸變化、你在 Garmin Connect 記錄的飲食與飲水，以及運動活動（摘要、心率等感測資料與 GPS 位置和路線，含裝置自動偵測的活動和你在 Garmin Connect 手動編輯的活動；只收你的裝置與帳號有產生的資料），與本機環境量測一起檢視。</p>
<p lang="en">This is a non-commercial university course project. It does not provide diagnosis, treatment advice or emergency monitoring. With your consent it receives the following through Garmin Connect: heart rate (including resting heart rate), steps, stress, Body Battery, blood oxygen (SpO2), respiration, sleep summaries, heart rate variability (HRV), body composition and weight, blood pressure, skin temperature, Health Snapshot sessions, VO2 max and fitness age, breathing variations during sleep, the food and water intake you log in Garmin Connect, and your activities (summaries, sensor readings, and GPS locations and routes, including activities your device detects automatically and activities you edit manually in Garmin Connect; only what your device and account produce). It is viewed alongside local environmental measurements.</p>
<p>在 Garmin Connect 取消連結只會停止之後的分享，不會刪除已收到的資料；要退出研究或要求刪除，請聯絡研究團隊。</p>
<p lang="en">Removing the connection in Garmin Connect only stops future sharing; it does not delete data already received. To leave the study or ask for deletion, contact the study team.</p>
{policy}
<form method="post" action="/garmin/connect">
<p><label>登錄碼 Enrollment code <input name="code" autocomplete="off" autocapitalize="characters" required maxlength="32"></label></p>
<p><button type="submit">前往 Garmin Connect 授權 Continue to Garmin Connect</button></p>
</form>"""
    return {
        "statusCode": status,
        "headers": _HEADERS,
        "body": _PAGE.format(title="連結你的 Garmin 帳號 Connect your Garmin account", body=body),
    }


def _redirect(location: str) -> dict[str, Any]:
    return {"statusCode": 302, "headers": {**_HEADERS, "location": location}, "body": ""}


def _form_fields(event: dict[str, Any]) -> dict[str, str] | None:
    body = event.get("body") or ""
    if event.get("isBase64Encoded"):
        try:
            body = base64.b64decode(body, validate=True).decode("utf-8")
        except ValueError:
            return None
    if len(body) > _MAX_FORM_BYTES:
        return None
    return {key: values[0] for key, values in urllib.parse.parse_qs(body).items()}


def _start(event: dict[str, Any], services: Services) -> dict[str, Any]:
    fields = _form_fields(event)
    code = (fields or {}).get("code", "").strip()
    if not code:
        return _form(services, 400, BAD_CODE)
    code_hash = hash_code(code)
    try:
        usable = services.registry.check_code(code_hash)
        if usable is None:
            return _form(services, 400, BAD_CODE)
        state, verifier, nonce = services.new_state(), services.new_verifier(), services.new_nonce()
        services.registry.save_state(state, verifier, code_hash, _digest(nonce))
    except _AWS_ERRORS:
        log.exception("could not start an authorization")
        return _page(503, UNAVAILABLE)
    response = _redirect(authorize_url(services.client_id, services.redirect_uri, state, verifier))
    response["cookies"] = [f"{_FLOW_COOKIE}={nonce}; Max-Age={_FLOW_MAX_AGE_S}; Path=/; Secure; HttpOnly; SameSite=Lax"]
    return response


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _flow_cookie(event: dict[str, Any]) -> str:
    for cookie in event.get("cookies") or []:
        name, _, value = cookie.partition("=")
        if name.strip() == _FLOW_COOKIE:
            return value.strip()
    return ""


def _unlink(services: Services, tokens: Tokens, user: str | None = None) -> None:
    """Remove a registration this project will not use, and the token staged for it. A failure leaves a user
    Garmin pushes for and the receiver drops (they have no period); it is logged for the operator."""
    try:
        services.api.delete_registration(tokens.access_token)
    except GarminError as error:
        log.error("could not remove an unusable Garmin registration (status %s)", error.status)
    if user is not None:
        _drop_token(services, user)


def _drop_token(services: Services, user: str) -> None:
    try:
        services.vault.delete(user)
    except _AWS_ERRORS:
        log.exception("could not delete a staged token")


def _callback(params: dict[str, str], cookie: str, services: Services) -> dict[str, Any]:
    # [INFERENCE] Garmin's PKCE specification documents only the success redirect; a declined consent is
    # assumed to follow RFC 6749 4.1.2.1 and carry `error`. The saved state, if any, expires on its own.
    if "error" in params:
        return _page(200, DECLINED)
    code, state = params.get("code"), params.get("state")
    if not code or not state:
        return _page(400, INVALID)
    if not _STATE.fullmatch(state):
        return _page(400, STATE_UNKNOWN)
    try:
        saved = services.registry.take_state(state)
    except _AWS_ERRORS:
        log.exception("could not read the authorization in progress")
        return _page(503, UNAVAILABLE)
    if saved is None or not hmac.compare_digest(_digest(cookie), saved.binding):
        return _page(400, STATE_UNKNOWN)
    verifier, code_hash = saved.verifier, saved.code_hash
    try:
        tokens = services.api.exchange_code(code, verifier, services.redirect_uri)
        user = services.api.user_id(tokens.access_token)
        granted = services.api.permissions(tokens.access_token)
    except GarminError as error:
        log.error("Garmin refused the authorization: %s", error)  # the message names the call and the status, never a token
        return _page(502, GARMIN_FAILED)
    if HEALTH_EXPORT not in granted:
        _unlink(services, tokens)
        return _page(403, PERMISSION_MISSING)
    # A period must never exist without a stored token (a withdrawal needs it to unregister the account), so
    # a new user's token is staged first and removed again if the enrolment is refused.
    try:
        staged = services.registry.open_period(user) is None
        if staged:
            services.vault.save(user, tokens)
    except _AWS_ERRORS:
        log.exception("could not store the tokens")
        return _page(503, UNAVAILABLE)
    try:
        _, created = services.registry.enroll(user, code_hash)
    except CodeRejected:
        _unlink(services, tokens, user if staged else None)
        return _page(403, CODE_REFUSED)
    except AlreadyLinked:
        log.warning("a Garmin user that already has an open period authorized again; nothing changed")
        return _page(409, ALREADY_LINKED)
    except _AWS_ERRORS:
        log.exception("could not open an authorization period")
        if staged:
            _drop_token(services, user)
        return _page(503, UNAVAILABLE)
    if not created:
        try:
            services.vault.save(user, tokens)  # the same participant authorized again: keep the newer token
        except _AWS_ERRORS:
            log.exception("could not store the tokens")
            return _page(503, TOKEN_NOT_STORED)
    return _page(200, CONNECTED)


def handle(event: dict[str, Any], services: Services) -> dict[str, Any]:
    route = event.get("routeKey")
    if route == "GET /garmin/connect":
        return _form(services)
    if route == "POST /garmin/connect":
        return _start(event, services)
    if route == "GET /garmin/callback":
        response = _callback(event.get("queryStringParameters") or {}, _flow_cookie(event), services)
        # The flow is over, whatever came of it: the browser drops its nonce.
        response["cookies"] = [f"{_FLOW_COOKIE}=; Max-Age=0; Path=/; Secure; HttpOnly; SameSite=Lax"]
        return response
    return _page(404, INVALID)


_services: Services | None = None


def _build_services(env: dict[str, str] | os._Environ[str]) -> Services:
    secret = json.loads(boto3.client("secretsmanager").get_secret_value(SecretId=env["CLIENT_SECRET_ID"])["SecretString"])
    client = Client(secret["client_id"], secret["client_secret"])
    return Services(
        registry=LinkRegistry(boto3.resource("dynamodb").Table(env["TABLE_NAME"])),
        api=GarminApi(client),
        vault=TokenVault(boto3.client("secretsmanager"), env["TOKEN_SECRET_PREFIX"]),
        client_id=client.client_id,
        redirect_uri=env["REDIRECT_URI"],
        privacy_policy_url=env.get("PRIVACY_POLICY_URL", ""),
    )


def lambda_handler(event: dict[str, Any], context: object) -> dict[str, Any]:
    """API Gateway HTTP API (payload 2.0) proxy handler."""
    global _services
    if _services is None:
        try:
            _services = _build_services(os.environ)
        except _AWS_ERRORS + (KeyError, ValueError):
            log.exception("the function is not configured")
            return _page(503, UNAVAILABLE)
    return handle(event, _services)
