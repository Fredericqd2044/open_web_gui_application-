"""Live-auth policy: production Cognito configuration, CloudMR identity
mapping (`sub` vs `custom:userId`), refresh disabled, Brain calls disabled.

Everything is mocked. The production values below are public identifiers
(pool, client, API ID), not secrets; tokens are signed with generated keys.
"""

import asyncio
import logging
import time

import httpx
import jwt
import pytest

import app_state
import main
from account_linking import (
    MSG_ACCOUNT_INCOMPLETE, AccountLinkService, CloudMRAuthConfig, LinkError,
)
from brain_client import BrainAPIError, BrainClient
from cognito_auth import CognitoIdTokenVerifier, TokenVerificationError
from conftest import USER_A, USER_B, body, csrf_from, headers, post_form, reply_text
from fakes import BRAIN_URL, public_jwk, rsa_key
from session_manager import SessionManager
from test_account_linking import ALICE, BOB, chat_code, link, open_page, sign_in_browser

URL = "/v1/chat/completions"

PROD = {
    "CLOUDMR_LIVE_AUTH_ENABLED": "true",
    "CLOUDMR_API_BASE_URL": "https://abcde12345.execute-api.us-east-1.amazonaws.com/Prod",
    "COGNITO_REGION": "us-east-1",
    "COGNITO_USER_POOL_ID": "us-east-1_EXAMPLE01",
    "COGNITO_APP_CLIENT_ID": "1example2client3id4abcdefg",
}
PROD_ISSUER = "https://cognito-idp.us-east-1.amazonaws.com/us-east-1_EXAMPLE01"
PROD_JWKS = PROD_ISSUER + "/.well-known/jwks.json"
PROD_CLIENT = "1example2client3id4abcdefg"
SWITCHES = ("CLOUDMR_TOKEN_REFRESH_ENABLED", "CLOUDMR_BRAIN_CALLS_ENABLED")


def _env(monkeypatch, **extra):
    for key in (*PROD, *SWITCHES):
        monkeypatch.delenv(key, raising=False)
    for key, value in {**PROD, **extra}.items():
        monkeypatch.setenv(key, value)
    return CloudMRAuthConfig.from_env()


# --------------------------------------------------- production configuration

def test_production_configuration_loads(monkeypatch):
    config = _env(monkeypatch)
    service = AccountLinkService.from_config(config, SessionManager())
    assert service.enabled
    assert service._verifier.issuer == PROD_ISSUER
    assert service._verifier.jwks_url == PROD_JWKS          # derived, not configured
    assert service._verifier.client_id == PROD_CLIENT
    assert service._brain.base_url == PROD["CLOUDMR_API_BASE_URL"]
    status = service.status()
    assert PROD_ISSUER in status and PROD_CLIENT in status and "refresh=disabled" in status


def test_refresh_and_brain_calls_are_off_by_default(monkeypatch):
    config = _env(monkeypatch)
    assert config.refresh_enabled is False and config.brain_calls_requested is False
    service = AccountLinkService.from_config(config, SessionManager())
    assert service.refresh_enabled is False
    assert service._brain.agent_calls_enabled is False


@pytest.mark.parametrize("value", ["1", "yes", "on", "", "enabled"])
def test_refresh_switch_needs_exact_true(monkeypatch, value):
    assert _env(monkeypatch, CLOUDMR_TOKEN_REFRESH_ENABLED=value).refresh_enabled is False


def _prod_verifier(key=None, kid="prod-kid-1"):
    """Production-configured verifier; JWKS served by a mock at the real URL."""
    calls = []

    def handle(request):
        calls.append(str(request.url))
        assert str(request.url) == PROD_JWKS
        return httpx.Response(200, json={"keys": [public_jwk(kid, key or rsa_key(1))]})

    verifier = CognitoIdTokenVerifier(
        "us-east-1", "us-east-1_EXAMPLE01", PROD_CLIENT, transport=httpx.MockTransport(handle),
    )
    return verifier, calls


def _prod_token(key=None, kid="prod-kid-1", **overrides):
    now = int(time.time())
    claims = {"sub": "0a1b2c3d-sub", "iss": PROD_ISSUER, "aud": PROD_CLIENT, "token_use": "id",
              "iat": now, "auth_time": now, "exp": now + 3600, "custom:userId": "9f8e7d6c-uid"}
    claims.update(overrides)
    claims = {k: v for k, v in claims.items() if v is not None}
    return jwt.encode(claims, key or rsa_key(1), algorithm="RS256", headers={"kid": kid})


def test_production_verifier_accepts_matching_token():
    verifier, calls = _prod_verifier()
    claims = asyncio.run(verifier.verify(_prod_token()))
    assert claims["sub"] == "0a1b2c3d-sub" and claims["custom:userId"] == "9f8e7d6c-uid"
    assert calls == [PROD_JWKS]


@pytest.mark.parametrize("overrides, reason", [
    ({"iss": "https://cognito-idp.us-east-1.amazonaws.com/us-east-1_bbPdHHBp6"}, "wrong_issuer"),
    ({"iss": "https://cognito-idp.us-east-1.amazonaws.com/us-east-1_EXAMPLE01/"}, "wrong_issuer"),
    ({"iss": "https://evil.example/us-east-1_EXAMPLE01"}, "wrong_issuer"),
    ({"aud": "someotherclientid000000000"}, "wrong_audience"),
    ({"aud": [PROD_CLIENT, "x"]}, "wrong_audience"),          # list containing ours: refused
    ({"token_use": "access"}, "wrong_token_use"),
    ({"custom:userId": None}, "missing_cloudmr_user_id"),
    ({"exp": int(time.time()) - 10}, "expired"),
])
def test_production_verifier_rejects(overrides, reason):
    verifier, _ = _prod_verifier()
    token = _prod_token(**overrides)
    with pytest.raises(TokenVerificationError) as exc:
        asyncio.run(verifier.verify(token))
    assert str(exc.value) == reason


def test_production_verifier_rejects_token_signed_by_other_key():
    verifier, _ = _prod_verifier()
    with pytest.raises(TokenVerificationError):
        asyncio.run(verifier.verify(_prod_token(key=rsa_key(7))))


# ------------------------------------------------------- CloudMR identity claim

@pytest.mark.parametrize("value, reason", [
    (None, "missing_cloudmr_user_id"),
    ("", "invalid_cloudmr_user_id"),
    ("   ", "invalid_cloudmr_user_id"),
    (12345, "invalid_cloudmr_user_id"),
    ("../../etc", "invalid_cloudmr_user_id"),
    ("a" * 129, "invalid_cloudmr_user_id"),
])
def test_cloudmr_user_id_claim_required_and_validated(value, reason):
    verifier, _ = _prod_verifier()
    with pytest.raises(TokenVerificationError) as exc:
        asyncio.run(verifier.verify(_prod_token(**{"custom:userId": value})))
    assert str(exc.value) == reason


def test_link_stores_sub_and_cloudmr_user_id_separately(client, browser, live, webui, sm):
    assert link(client, browser, webui).status_code == 200
    record = sm._tokens[USER_A]
    assert record.account_id == "sub-alice-0001"             # Cognito sub
    assert record.cloudmr_user_id == "cmr-uid-alice-0001"    # custom:userId (resource owner)
    assert sm.get_cloudmr_user_id(USER_A) == "cmr-uid-alice-0001"
    client.post(URL, json=body(), headers=headers())
    ((key, _),) = sm._sessions.items()
    assert key[:3] == (USER_A, "sub-alice-0001", "cmr-uid-alice-0001")


def test_response_body_user_id_is_ignored(client, browser, live, webui, sm, brain_auth):
    brain_auth.login_mode = "body_user_id_lies"              # body says Bob's user_id
    assert link(client, browser, webui).status_code == 200
    assert sm._tokens[USER_A].cloudmr_user_id == "cmr-uid-alice-0001"  # from verified token


@pytest.mark.parametrize("mode", ["no_cloudmr_id", "bad_cloudmr_id"])
def test_account_without_cloudmr_user_id_cannot_link(client, browser, live, webui, sm, brain_auth, mode):
    brain_auth.login_mode = mode
    r = link(client, browser, webui)
    assert MSG_ACCOUNT_INCOMPLETE.split(",")[0] in r.text
    assert not sm.is_authenticated(USER_A) and USER_A not in sm._tokens


def test_wrong_issuer_from_login_is_rejected(client, browser, live, webui, sm, brain_auth):
    brain_auth.login_mode = "bad_issuer"
    r = link(client, browser, webui)
    assert "temporarily unavailable" in r.text and not sm.is_authenticated(USER_A)


def test_wrong_audience_from_login_is_rejected(live, sm, brain_auth):
    brain_auth.login_mode = "bad_token"
    with pytest.raises(LinkError) as exc:
        asyncio.run(live.link_with_password(USER_A, *ALICE[:2]))
    assert exc.value.code == "token_rejected" and not sm.is_authenticated(USER_A)


def test_same_sub_different_cloudmr_user_id_is_an_account_switch(clock):
    mgr = SessionManager(clock=clock)
    mgr.set_token(USER_A, "t1", clock() + 3600, "sub-1", cloudmr_user_id="uid-1")
    s1 = mgr.get_or_create_session(USER_A, "chat-1")
    mgr.set_token(USER_A, "t2", clock() + 3600, "sub-1", cloudmr_user_id="uid-2")
    assert mgr.session_count(USER_A) == 0
    assert mgr.get_or_create_session(USER_A, "chat-1") != s1


def test_cloudmr_user_id_is_required_by_session_manager(clock):
    mgr = SessionManager(clock=clock)
    with pytest.raises(TypeError):
        mgr.set_token(USER_A, "t", clock() + 3600, "sub-1")      # keyword is mandatory
    for bad in ("", "  ", None):
        with pytest.raises(ValueError):
            mgr.set_token(USER_A, "t", clock() + 3600, "sub-1", cloudmr_user_id=bad)


def test_refresh_must_keep_cloudmr_user_id(live_refresh, sm, brain_auth):
    asyncio.run(live_refresh.link_with_password(USER_A, *ALICE[:2]))
    brain_auth.refresh_mode = "other_cloudmr_id"
    sm._tokens[USER_A].expires_at = time.time() - 1
    assert asyncio.run(live_refresh.refresh(USER_A)) is False
    assert USER_A not in sm._tokens                           # unlinked, not merged


# ------------------------------------------------------ refresh disabled (live)

def test_refresh_token_is_not_retained(live, sm, brain_auth):
    asyncio.run(live.link_with_password(USER_A, *ALICE[:2]))
    assert len(brain_auth.refresh_tokens) == 1                # CloudMR issued one...
    assert sm._tokens[USER_A].refresh_token is None           # ...the adapter dropped it
    assert sm.get_refresh_context(USER_A) is None


def test_expired_token_requires_reauthentication(client, live, sm, brain_auth):
    asyncio.run(live.link_with_password(USER_A, *ALICE[:2]))
    chat = headers()["X-OpenWebUI-Chat-Id"]
    assert "account is connected" in reply_text(client.post(URL, json=body(), headers=headers(chat_id=chat)))

    sm._tokens[USER_A].expires_at = time.time() - 1
    text = reply_text(client.post(URL, json=body(), headers=headers(chat_id=chat)))
    assert main.MSG_AUTH_REQUIRED_TITLE in text and "/link/start?code=" in text
    assert brain_auth.refresh_calls == 0
    assert sm.cleanup_expired()[0] == 1 and USER_A not in sm._tokens   # dead record removed

    asyncio.run(live.link_with_password(USER_A, *ALICE[:2]))          # sign in again
    assert "account is connected" in reply_text(client.post(URL, json=body(), headers=headers(chat_id=chat)))


def test_refresh_disabled_even_with_a_stored_refresh_token(live, sm, brain_auth):
    sm.set_token(USER_A, "t", time.time() + 3600, "sub-alice-0001", refresh_token="r",
                 cloudmr_user_id="cmr-uid-alice-0001")
    sm._tokens[USER_A].expires_at = time.time() - 1
    assert not live.can_refresh(USER_A)
    assert asyncio.run(live.refresh(USER_A)) is False and brain_auth.refresh_calls == 0


# ------------------------------------------------------------ Brain calls off

def test_live_auth_does_not_enable_brain_calls(monkeypatch, caplog):
    config = _env(monkeypatch, CLOUDMR_BRAIN_CALLS_ENABLED="true", CLOUDMR_TOKEN_REFRESH_ENABLED="")
    assert config.brain_calls_requested is True
    service = AccountLinkService.from_config(config, SessionManager())
    assert service.enabled and service._brain.agent_calls_enabled is False
    assert app_state.BRAIN_CALLS_ENABLED is False

    monkeypatch.setattr(app_state, "_config", config)
    caplog.set_level(logging.INFO)
    app_state.log_startup_status(logging.getLogger("test"))
    assert "CLOUDMR_BRAIN_CALLS_ENABLED=true ignored" in caplog.text


def test_sign_in_client_refuses_agent_chat_without_network():
    sent = []
    client = BrainClient(BRAIN_URL, transport=httpx.MockTransport(lambda r: sent.append(r)))
    with pytest.raises(BrainAPIError) as exc:
        asyncio.run(client.chat("list my jobs", "tok", "session"))
    assert exc.value.code == "agent_calls_disabled" and sent == []


@pytest.mark.parametrize("value", [1, "true", "yes", None])
def test_agent_calls_flag_must_be_literal_true(value):
    assert BrainClient(BRAIN_URL, agent_calls_enabled=value).agent_calls_enabled is False


def test_authenticated_chat_contacts_only_auth_endpoints(client, browser, live, webui, sm, brain_auth, cognito):
    """A linked user's chat is answered by the mock; no Brain request is made."""
    link(client, browser, webui)
    logins, jwks = brain_auth.login_calls, cognito.jwks_calls
    for _ in range(3):
        text = reply_text(client.post(URL, json=body("submit an MRI job"), headers=headers()))
        assert "No request was sent to CloudMR" in text
    assert (brain_auth.login_calls, brain_auth.refresh_calls, cognito.jwks_calls) == (logins, 0, jwks)


def test_brain_chat_is_called_only_through_the_gated_agent_client():
    """Only main.py calls .chat(), and only on app_state.agent_client (None by default)."""
    import ast
    import pathlib
    root = pathlib.Path(__file__).resolve().parents[1]
    for name in ("main.py", "link_app.py", "account_linking.py", "app_state.py", "server.py"):
        tree = ast.parse((root / name).read_text())
        calls = [n for n in ast.walk(tree)
                 if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "chat"]
        if name != "main.py":
            assert calls == [], f"{name} calls .chat()"
            continue
        assert [c.func.value.id for c in calls] == ["agent"]
    source = (root / "main.py").read_text()
    assert "agent = app_state.agent_client" in source and "if agent is not None:" in source


# --------------------------------------------- isolation, switching, browser

def test_account_switch_drops_previous_sessions(client, browser, live, webui, sm):
    link(client, browser, webui, account=ALICE)
    chat = headers()["X-OpenWebUI-Chat-Id"]
    client.post(URL, json=body(), headers=headers(chat_id=chat))
    alice_session = next(iter(sm._sessions.values())).session_id

    link(client, browser, webui, account=BOB)
    assert sm._tokens[USER_A].cloudmr_user_id == "cmr-uid-bob-0002"
    assert sm.session_count(USER_A) == 0
    client.post(URL, json=body(), headers=headers(chat_id=chat))
    ((key, rec),) = sm._sessions.items()
    assert key[1:3] == ("sub-bob-0002", "cmr-uid-bob-0002") and rec.session_id != alice_session


def test_two_users_same_cloudmr_account_get_separate_sessions(live, sm):
    asyncio.run(live.link_with_password(USER_A, *ALICE[:2]))
    asyncio.run(live.link_with_password(USER_B, *ALICE[:2]))
    a = sm.get_session_context(USER_A, "chat-x")
    b = sm.get_session_context(USER_B, "chat-x")
    assert a.session_id != b.session_id and a.cloudmr_user_id == b.cloudmr_user_id
    live.unlink(USER_A)
    assert sm.is_authenticated(USER_B) and not sm.is_authenticated(USER_A)


def test_login_requires_current_browser_identity(client, browser, live, webui, sm, brain_auth):
    cookie = sign_in_browser(browser, webui, USER_A)
    page = open_page(browser, chat_code(client))
    webui.sign_out(cookie)                                    # Open WebUI session ended
    r = post_form(browser, "/link/login",
                  {"csrf": csrf_from(page.text), "email": ALICE[0], "password": ALICE[1]})
    assert r.status_code in (401, 403) and brain_auth.login_calls == 0
    assert not sm.is_authenticated(USER_A)


def test_login_posts_only_to_configured_cloudmr_api(client, browser, live, webui, brain_auth):
    seen = []
    original = brain_auth.transport.handle_async_request

    async def spy(request):
        seen.append((request.method, str(request.url)))
        return await original(request)

    brain_auth.transport.handle_async_request = spy
    link(client, browser, webui)
    assert seen == [("POST", f"{BRAIN_URL}/api/auth/login")]
