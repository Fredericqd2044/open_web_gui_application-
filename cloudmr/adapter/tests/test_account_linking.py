"""End-to-end account linking: chat -> link code -> browser page -> CloudMR sign-in.

Uses mocked CloudMR auth, generated Cognito keys and a fake Open WebUI session
endpoint. Never contacts a real service."""

import asyncio
import re

import pytest
from fastapi.testclient import TestClient

import app_state
import link_app
import main
from account_linking import LinkError
from conftest import (
    LINK_ORIGIN, USER_A, USER_B, body, csrf_from, headers, link_code_from, post_form, reply_text,
    submit_login,
)

URL = "/v1/chat/completions"
ALICE = ("alice@example.invalid", "correct-horse-A1", "sub-alice-0001")
BOB = ("bob@example.invalid", "correct-horse-B2", "sub-bob-0002")


def chat_code(client, user=USER_A) -> str:
    r = client.post(URL, json=body(), headers=headers(user=user))
    assert r.status_code == 200
    return link_code_from(reply_text(r))


def open_page(browser, code):
    """GET /link/start then follow to /link. Returns the /link response."""
    r = browser.get(f"/link/start?code={code}")
    assert r.status_code == 303 and r.headers["location"] == "/link", r.text
    return browser.get("/link")


def sign_in_browser(browser, webui, user):
    cookie = webui.sign_in(user)
    browser.cookies.set("token", cookie)
    return cookie


def link(client, browser, webui, user=USER_A, account=ALICE):
    sign_in_browser(browser, webui, user)
    page = open_page(browser, chat_code(client, user))
    r = submit_login(browser,
                  {"csrf": csrf_from(page.text), "email": account[0], "password": account[1]})
    return r


# ------------------------------------------------------------------ success

def test_successful_linking_end_to_end(client, browser, live, webui, sm, brain_auth):
    r = client.post(URL, json=body("hi"), headers=headers())
    text = reply_text(r)
    assert main.MSG_AUTH_REQUIRED_TITLE in text
    assert f"{LINK_ORIGIN}/link/start?code=" in text
    assert "password" in text.lower()  # warns never to type it in chat

    sign_in_browser(browser, webui, USER_A)
    page = open_page(browser, link_code_from(text))
    assert page.status_code == 200 and "Connect your CloudMR account" in page.text

    r = post_form(browser, "/link/login",
                  {"csrf": csrf_from(page.text), "email": ALICE[0], "password": ALICE[1]})
    assert r.status_code == 200 and "CloudMR account connected" in r.text

    assert sm.is_authenticated(USER_A)
    assert sm.get_account_id(USER_A) == ALICE[2]          # verified Cognito sub
    assert brain_auth.login_calls == 1

    chat = client.post(URL, json=body("list my jobs"), headers=headers())
    reply = reply_text(chat)
    assert "account is connected" in reply and "list my jobs" in reply
    assert sm.session_count(USER_A) == 1
    stored = sm._tokens[USER_A]
    assert stored.refresh_token is None                    # refresh disabled: not retained
    issued_refresh = list(brain_auth.refresh_tokens)
    assert len(issued_refresh) == 1
    for secret in (stored.token, *issued_refresh, ALICE[1]):
        assert secret not in chat.text and secret not in r.text and secret not in page.text


def test_expiry_comes_from_verified_token(client, browser, live, webui, sm, cognito):
    link(client, browser, webui)
    import jwt
    claims = jwt.decode(sm._tokens[USER_A].token, options={"verify_signature": False})
    assert sm._tokens[USER_A].expires_at == float(claims["exp"])


def test_page_session_cookie_attributes(client, browser, live, webui):
    sign_in_browser(browser, webui, USER_A)
    r = browser.get(f"/link/start?code={chat_code(client)}")
    cookie = r.headers["set-cookie"].lower()
    for attr in ("httponly", "samesite=strict", "path=/link", "max-age=900"):
        assert attr in cookie


def test_security_headers(browser, live, webui):
    r = browser.get("/link")
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
    assert r.headers["cache-control"] == "no-store"
    # never "no-referrer": browsers then send `Origin: null` on the form POST
    assert r.headers["referrer-policy"] == "same-origin"
    assert r.headers["x-frame-options"] == "DENY"


# --------------------------------------------------------- sign-in failures

def _page(client, browser, webui):
    sign_in_browser(browser, webui, USER_A)
    return open_page(browser, chat_code(client))


@pytest.mark.parametrize("email,password", [
    (ALICE[0], "wrong-password"),
    ("nobody@example.invalid", "whatever"),     # 404 shown exactly like a bad password
])
def test_invalid_credentials(client, browser, live, webui, sm, email, password):
    page = _page(client, browser, webui)
    r = submit_login(browser, {"csrf": csrf_from(page.text), "email": email, "password": password})
    assert r.status_code == 200 and "Incorrect email or password. Please try again." in r.text
    assert "<input id=password" in r.text and f'value="{email}"' in r.text      # still on the form
    assert password not in r.text
    assert not sm.is_authenticated(USER_A)


def test_too_many_failed_attempts_end_the_page_session(client, browser, live, webui, sm):
    page = _page(client, browser, webui)
    csrf = csrf_from(page.text)
    for _ in range(4):
        r = submit_login(browser, {"csrf": csrf, "email": ALICE[0], "password": "bad"})
        assert r.status_code == 200
    r = submit_login(browser, {"csrf": csrf, "email": ALICE[0], "password": "bad"})
    assert r.status_code == 429
    r = submit_login(browser, {"csrf": csrf, "email": ALICE[0], "password": ALICE[1]})
    assert r.status_code == 400 and not sm.is_authenticated(USER_A)


@pytest.mark.parametrize("mode,expected", [
    ("challenge", "multi-factor authentication"),
    ("malformed", "multi-factor authentication"),
    ("not_json", "temporarily unavailable"),
    ("http_502", "temporarily unavailable"),
    ("network", "temporarily unavailable"),
    ("bad_token", "temporarily unavailable"),    # token for another app client
])
def test_challenges_and_bad_responses(client, browser, live, webui, sm, brain_auth, mode, expected):
    page = _page(client, browser, webui)
    brain_auth.login_mode = mode
    r = submit_login(browser, {"csrf": csrf_from(page.text), "email": ALICE[0], "password": ALICE[1]})
    assert r.status_code == 200 and expected in r.text
    assert not sm.is_authenticated(USER_A)


def test_jwks_unavailable_fails_closed(client, browser, live, webui, sm, cognito):
    page = _page(client, browser, webui)
    cognito.jwks_mode = "network"
    r = submit_login(browser, {"csrf": csrf_from(page.text), "email": ALICE[0], "password": ALICE[1]})
    assert "temporarily unavailable" in r.text and not sm.is_authenticated(USER_A)


@pytest.mark.parametrize("data", [
    {"email": "", "password": "x"},
    {"email": "a@b", "password": ""},
    {"email": "a" * 300, "password": "x"},
    {"email": "a@b", "password": "p" * 300},
])
def test_invalid_form_input_not_sent_upstream(client, browser, live, webui, brain_auth, data):
    page = _page(client, browser, webui)
    r = submit_login(browser, {"csrf": csrf_from(page.text), **data})
    assert r.status_code == 200 and brain_auth.login_calls == 0


# ------------------------------------------------------------- link codes

def test_expired_link_code(client, browser, live, webui, link_clock):
    sign_in_browser(browser, webui, USER_A)
    code = chat_code(client)
    link_clock.advance(10 * 60 + 1)
    r = browser.get(f"/link/start?code={code}")
    assert r.status_code == 400 and "Link not valid" in r.text


def test_reused_link_code(client, browser, live, webui, monkeypatch):
    sign_in_browser(browser, webui, USER_A)
    code = chat_code(client)
    assert browser.get(f"/link/start?code={code}").status_code == 303
    # Same browser, same user, page session still open: back to that page, nothing new created.
    sid = browser.cookies.get("cloudmr_link_sid")
    r = browser.get(f"/link/start?code={code}")
    assert r.status_code == 303 and r.headers["location"] == "/link" and "set-cookie" not in r.headers
    assert browser.cookies.get("cloudmr_link_sid") == sid
    # Any other browser (no page session): the used code is worthless.
    other = TestClient(link_app.app, base_url=LINK_ORIGIN, follow_redirects=False)
    sign_in_browser(other, webui, USER_A)
    r = other.get(f"/link/start?code={code}")
    assert r.status_code == 400 and "Link not valid" in r.text and "set-cookie" not in r.headers


def test_code_used_by_different_user_is_rejected_and_burned(client, browser, live, webui):
    code = chat_code(client, user=USER_A)                 # A's link, copied from A's chat
    sign_in_browser(browser, webui, USER_B)               # B's browser
    r = browser.get(f"/link/start?code={code}")
    assert r.status_code == 400 and "different" in r.text
    assert "set-cookie" not in r.headers
    sign_in_browser(browser, webui, USER_A)               # burned: useless to A now
    assert browser.get(f"/link/start?code={code}").status_code == 400


def test_code_in_browser_without_open_webui_session(client, browser, live, webui):
    code = chat_code(client)
    r = browser.get(f"/link/start?code={code}")           # no Open WebUI cookie
    assert r.status_code == 401 and "Sign in to Open WebUI" in r.text
    sign_in_browser(browser, webui, USER_A)               # not burned by the failed attempt
    assert browser.get(f"/link/start?code={code}").status_code == 303


def test_forged_open_webui_session_cookie(client, browser, live, webui):
    code = chat_code(client)
    browser.cookies.set("token", "eyJhbGciOiJIUzI1NiJ9.forged.c2ln")   # unknown to Open WebUI
    assert browser.get(f"/link/start?code={code}").status_code == 401


@pytest.mark.parametrize("cookie", ["sk-1234567890abcdef", "not a jwt", "a.b.c\r\nX-Evil: 1", "x" * 5000])
def test_non_session_cookies_never_sent_to_open_webui(client, browser, live, webui, cookie):
    code = chat_code(client)
    browser.cookies.set("token", cookie)
    assert browser.get(f"/link/start?code={code}").status_code == 401
    assert webui.calls == 0


@pytest.mark.parametrize("mode", ["network", "http_500"])
def test_open_webui_unreachable_fails_closed(client, browser, live, webui, mode):
    sign_in_browser(browser, webui, USER_A)
    code = chat_code(client)
    webui.mode = mode
    assert browser.get(f"/link/start?code={code}").status_code == 503


@pytest.mark.parametrize("query", ["", "?code=", "?code=short", "?code=" + "A" * 44, "?code=%00"])
def test_missing_or_malformed_code(browser, live, webui, query):
    sign_in_browser(browser, webui, USER_A)
    assert browser.get(f"/link/start{query}").status_code == 400


def test_user_id_in_query_or_form_is_ignored(client, browser, live, webui, sm):
    sign_in_browser(browser, webui, USER_A)
    code = chat_code(client)
    browser.get(f"/link/start?code={code}&user_id={USER_B}")
    page = browser.get("/link")
    post_form(browser, "/link/login", {"csrf": csrf_from(page.text), "email": ALICE[0],
                                       "password": ALICE[1], "user_id": USER_B, "account_id": "evil",
                                       "expires_at": "9999999999"})
    assert sm.is_authenticated(USER_A) and not sm.is_authenticated(USER_B)
    assert sm.get_account_id(USER_A) == ALICE[2]


def test_codes_per_user_are_bounded(client, live):
    for _ in range(20):
        chat_code(client)
    assert len(live.codes) == 5


# ---------------------------------------------- CSRF / origin / fixation

def _ready(client, browser, webui):
    page = _page(client, browser, webui)
    return csrf_from(page.text)


def test_csrf_token_mismatch(client, browser, live, webui, sm):
    _ready(client, browser, webui)
    r = post_form(browser, "/link/login", {"csrf": "A" * 43, "email": ALICE[0], "password": ALICE[1]})
    assert r.status_code == 403 and not sm.is_authenticated(USER_A)
    assert browser.get("/link").status_code == 400        # page session destroyed


def test_missing_csrf_token(client, browser, live, webui, sm):
    _ready(client, browser, webui)
    r = post_form(browser, "/link/login", {"email": ALICE[0], "password": ALICE[1]})
    assert r.status_code == 403 and not sm.is_authenticated(USER_A)


@pytest.mark.parametrize("origin", [None, "null", "http://evil.example", "http://127.0.0.1:3000",
                                    "http://localhost:8001", "https://127.0.0.1:8001"])
def test_cross_origin_post_rejected(client, browser, live, webui, sm, brain_auth, origin):
    csrf = _ready(client, browser, webui)
    r = post_form(browser, "/link/login", {"csrf": csrf, "email": ALICE[0], "password": ALICE[1]},
                  origin=origin)
    assert r.status_code == 403 and brain_auth.login_calls == 0 and not sm.is_authenticated(USER_A)


def test_cross_site_fetch_metadata_rejected(client, browser, live, webui, brain_auth):
    csrf = _ready(client, browser, webui)
    r = post_form(browser, "/link/login", {"csrf": csrf, "email": ALICE[0], "password": ALICE[1]},
                  **{"Sec-Fetch-Site": "cross-site"})
    assert r.status_code == 403 and brain_auth.login_calls == 0


def test_json_body_rejected(client, browser, live, webui):
    csrf = _ready(client, browser, webui)
    r = browser.post("/link/login", json={"csrf": csrf}, headers={"Origin": LINK_ORIGIN})
    assert r.status_code == 415


def test_duplicate_form_fields_rejected(client, browser, live, webui, brain_auth):
    csrf = _ready(client, browser, webui)
    r = browser.post("/link/login", content=f"csrf={csrf}&email=a&email=b&password=x",
                     headers={"Origin": LINK_ORIGIN, "Content-Type": "application/x-www-form-urlencoded"})
    assert r.status_code == 400 and brain_auth.login_calls == 0


@pytest.mark.parametrize("host", ["evil.example", "127.0.0.1:8000", "cloudmr-adapter:8001", "localhost:8001"])
def test_wrong_host_rejected(client, browser, live, webui, host):
    """DNS-rebinding protection: even a fully valid request is refused on another Host."""
    sign_in_browser(browser, webui, USER_A)
    code = chat_code(client)
    r = browser.get(f"/link/start?code={code}", headers={"Host": host})
    assert r.status_code == 400 and r.text == "Invalid host"
    assert browser.get(f"/link/start?code={code}").status_code == 303   # code untouched


def test_forged_page_session_cookie(browser, live, webui):
    sign_in_browser(browser, webui, USER_A)
    browser.cookies.set("cloudmr_link_sid", "A" * 43, path="/link")
    assert browser.get("/link").status_code == 400


def test_session_fixation_with_another_users_page_session(client, live, webui, sm):
    """An attacker (B) plants their own valid page-session cookie in A's browser."""
    attacker = TestClient(link_app.app, base_url=LINK_ORIGIN, follow_redirects=False)
    attacker.cookies.set("token", webui.sign_in(USER_B))
    attacker.get(f"/link/start?code={chat_code(client, user=USER_B)}")
    planted = attacker.cookies.get("cloudmr_link_sid")
    assert planted

    victim = TestClient(link_app.app, base_url=LINK_ORIGIN, follow_redirects=False)
    victim.cookies.set("token", webui.sign_in(USER_A))
    victim.cookies.set("cloudmr_link_sid", planted, path="/link")
    assert victim.get("/link").status_code == 400                  # identity mismatch
    page = attacker.get("/link")                                   # and the planted session is dead
    assert page.status_code == 400
    assert not sm.is_authenticated(USER_A) and not sm.is_authenticated(USER_B)


def test_open_webui_user_switch_after_start(client, browser, live, webui, sm):
    csrf = _ready(client, browser, webui)
    sign_in_browser(browser, webui, USER_B)                # different Open WebUI user now
    r = post_form(browser, "/link/login", {"csrf": csrf, "email": ALICE[0], "password": ALICE[1]})
    assert r.status_code == 400
    assert not sm.is_authenticated(USER_A) and not sm.is_authenticated(USER_B)


def test_open_webui_logout_after_start(client, browser, live, webui, sm):
    page = _page(client, browser, webui)
    webui.sign_out(browser.cookies.get("token"))
    r = post_form(browser, "/link/login", {"csrf": csrf_from(page.text), "email": ALICE[0], "password": ALICE[1]})
    assert r.status_code == 401 and not sm.is_authenticated(USER_A)


# --------------------------------------- account switching / logout / races

def test_account_switching_via_page(client, browser, live, webui, sm):
    link(client, browser, webui, account=ALICE)
    client.post(URL, json=body(), headers=headers())
    assert sm.session_count(USER_A) == 1
    r = link(client, browser, webui, account=BOB)
    assert "connected" in r.text
    assert sm.get_account_id(USER_A) == BOB[2]
    assert sm.session_count(USER_A) == 0                  # Alice's sessions are gone


def test_unlink_via_page(client, browser, live, webui, sm):
    link(client, browser, webui)
    client.post(URL, json=body(), headers=headers())
    page = open_page(browser, chat_code(client))
    assert "Disconnect CloudMR account" in page.text
    r = post_form(browser, "/link/unlink", {"csrf": csrf_from(page.text)})
    assert r.status_code == 200 and "disconnected" in r.text
    assert not sm.is_authenticated(USER_A) and sm.session_count(USER_A) == 0
    assert sm.get_refresh_context(USER_A) is None
    assert main.MSG_AUTH_REQUIRED_TITLE in reply_text(client.post(URL, json=body(), headers=headers()))


def test_unlink_requires_csrf_and_origin(client, browser, live, webui, sm):
    link(client, browser, webui)
    page = open_page(browser, chat_code(client))
    csrf = csrf_from(page.text)
    assert post_form(browser, "/link/unlink", {"csrf": csrf}, origin="http://evil.example").status_code == 403
    assert sm.is_authenticated(USER_A)
    page = open_page(browser, chat_code(client))
    assert post_form(browser, "/link/unlink", {"csrf": "B" * 43}).status_code == 403
    assert sm.is_authenticated(USER_A)


def test_concurrent_linking_attempts_exactly_one_wins(live, sm, brain_auth):
    async def scenario():
        brain_auth.gate = asyncio.Event()
        a = asyncio.create_task(live.link_with_password(USER_A, *ALICE[:2]))
        b = asyncio.create_task(live.link_with_password(USER_A, *BOB[:2]))
        await asyncio.sleep(0.05)
        brain_auth.gate.set()
        return await asyncio.gather(a, b, return_exceptions=True)

    results = asyncio.run(scenario())
    errors = [r for r in results if isinstance(r, Exception)]
    assert len(errors) == 1 and isinstance(errors[0], LinkError) and errors[0].code == "stale"
    winner = ALICE if results[0] is None else BOB
    assert sm.get_account_id(USER_A) == winner[2]


def test_logout_during_in_flight_login_is_not_undone(live, sm, brain_auth):
    async def scenario():
        brain_auth.gate = asyncio.Event()
        task = asyncio.create_task(live.link_with_password(USER_A, *ALICE[:2]))
        await asyncio.sleep(0.05)
        live.unlink(USER_A)                               # user disconnects meanwhile
        brain_auth.gate.set()
        return await asyncio.gather(task, return_exceptions=True)

    (result,) = asyncio.run(scenario())
    assert isinstance(result, LinkError) and result.code == "stale"
    assert not sm.is_authenticated(USER_A)


def test_different_users_link_different_accounts(client, live, webui, sm):
    for user, account in ((USER_A, ALICE), (USER_B, BOB)):
        b = TestClient(link_app.app, base_url=LINK_ORIGIN, follow_redirects=False)
        link(client, b, webui, user=user, account=account)
    chat = headers()["X-OpenWebUI-Chat-Id"]
    client.post(URL, json=body(), headers=headers(user=USER_A, chat_id=chat))
    client.post(URL, json=body(), headers=headers(user=USER_B, chat_id=chat))
    keys = list(sm._sessions)
    assert {(k[0], k[1]) for k in keys} == {(USER_A, ALICE[2]), (USER_B, BOB[2])}
    assert sm._tokens[USER_A].token != sm._tokens[USER_B].token


# --------------------------------------------------------- disabled / scope

def test_disabled_deployment_shows_notice_and_calls_nothing(client, browser, sm, webui, monkeypatch):
    monkeypatch.setattr(app_state, "LINK_PUBLIC_ORIGIN", LINK_ORIGIN)
    sign_in_browser(browser, webui, USER_A)
    page = open_page(browser, chat_code(client))            # identity binding still works
    assert "not enabled" in page.text and "<input id=password" not in page.text
    # No form is rendered; even a hand-made POST with a valid CSRF token is refused.
    csrf = app_state.link_service.pages.get(browser.cookies.get("cloudmr_link_sid")).csrf_token
    r = submit_login(browser, {"csrf": csrf, "email": "a", "password": "b"})
    assert "not enabled" in r.text and not sm.is_authenticated(USER_A)


def test_background_tasks_never_create_link_codes(client, live):
    for task in ("title_generation", "follow_up_generation", "tags_generation", "function_calling"):
        client.post(URL, json=body(), headers=headers(task=f"v1:{task}"))
    assert len(live.codes) == 0


def test_routes_are_split_between_ports(client, browser, live, webui):
    assert client.get("/link").status_code == 404                     # API port: no linking page
    assert client.get("/link/start?code=x").status_code == 404
    assert browser.get("/v1/models").status_code == 404               # link port: no API
    assert browser.post("/v1/chat/completions", json={}).status_code == 404
    assert browser.get("/docs").status_code == 404 and browser.get("/openapi.json").status_code == 404


def test_no_secrets_in_logs(client, browser, live, webui, sm, brain_auth, caplog):
    caplog.set_level("DEBUG")
    sign_in_browser(browser, webui, USER_A)
    code = chat_code(client)
    page = open_page(browser, code)
    post_form(browser, "/link/login", {"csrf": csrf_from(page.text), "email": ALICE[0], "password": "wrong-pw-xyz"})
    page = browser.get("/link")
    post_form(browser, "/link/login", {"csrf": csrf_from(page.text), "email": ALICE[0], "password": ALICE[1]})
    client.post(URL, json=body(), headers=headers())
    record = sm._tokens[USER_A]
    # Exclude the *test client's* own httpx request lines (it requests the
    # linking URL itself); everything the adapter logged is kept.
    logs = "\n".join(r.getMessage() for r in caplog.records
                     if not (r.name == "httpx" and LINK_ORIGIN in r.getMessage()))
    for secret in (ALICE[1], "wrong-pw-xyz", ALICE[0], record.token, *brain_auth.refresh_tokens, code,
                   browser.cookies.get("token"), record.account_id, record.cloudmr_user_id):
        assert secret not in logs
    assert not re.search(r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.", logs)


# ------------------------------------------- one adapter per Open WebUI instance

def test_no_session_message_names_original_instance_by_default(client, browser, live, webui):
    assert app_state.OPEN_WEBUI_PUBLIC_URL == "http://127.0.0.1:3000"
    r = browser.get(f"/link/start?code={chat_code(client)}")
    assert r.status_code == 401
    assert "not signed in to Open WebUI at http://127.0.0.1:3000." in r.text


def test_no_session_message_names_configured_instance(client, browser, live, webui, monkeypatch):
    monkeypatch.setattr(app_state, "OPEN_WEBUI_PUBLIC_URL", "http://localhost:3001")
    r = browser.get(f"/link/start?code={chat_code(client)}")
    assert r.status_code == 401
    assert "Open WebUI at http://localhost:3001." in r.text and "3000" not in r.text


@pytest.mark.parametrize("value", [
    "localhost:3001", "ftp://localhost:3001", "http://localhost:3001/path",
    "http://localhost:3001?x=1", "http://localhost:3001#f", "http://user@localhost:3001", "http://",
])
def test_instance_urls_must_be_plain_origins(value):
    with pytest.raises(RuntimeError, match="OPEN_WEBUI_PUBLIC_URL"):
        app_state._origin(value, "OPEN_WEBUI_PUBLIC_URL", "http://127.0.0.1:3000")


def test_instance_origin_normalised():
    assert app_state._origin("http://localhost:3001/", "X", "y") == "http://localhost:3001"


# ------------------------------- failed sign-in: stay on the form, same link

def _form(r):
    assert r.status_code == 200 and "<input id=password" in r.text, r.text
    return r


def test_wrong_then_correct_password_on_the_same_page(client, browser, live, webui, sm, brain_auth):
    sign_in_browser(browser, webui, USER_A)
    code = chat_code(client)
    page = open_page(browser, code)
    csrf = csrf_from(page.text)
    r = _form(submit_login(browser, {"csrf": csrf, "email": ALICE[0], "password": "wrong-password"}))
    assert "Incorrect email or password. Please try again." in r.text
    assert "4 sign-in attempts left" in r.text and not sm.is_authenticated(USER_A)
    # Re-enter on the same form: no new chat link, same CSRF token.
    assert csrf_from(r.text) == csrf
    r = submit_login(browser, {"csrf": csrf, "email": ALICE[0], "password": ALICE[1]})
    assert r.status_code == 200 and "CloudMR account connected" in r.text
    assert sm.is_authenticated(USER_A) and brain_auth.login_calls == 2
    # Success ends the page session; neither the page nor the used link reopens it.
    assert browser.get("/link").status_code == 400
    assert browser.get(f"/link/start?code={code}").status_code == 400


def test_failure_notice_is_shown_once(client, browser, live, webui):
    page = _page(client, browser, webui)
    r = _form(submit_login(browser, {"csrf": csrf_from(page.text), "email": ALICE[0], "password": "bad"}))
    assert "Incorrect email or password" in r.text
    r = _form(browser.get("/link"))                    # reload: plain form, nothing resubmitted
    assert "Incorrect email or password" not in r.text and 'value=""' in r.text
    assert "4 sign-in attempts left" in r.text         # the count itself persists


def test_reopening_link_after_failure_resumes_with_attempts_kept(client, browser, live, webui, brain_auth):
    sign_in_browser(browser, webui, USER_A)
    code = chat_code(client)
    csrf = csrf_from(open_page(browser, code).text)
    for _ in range(2):
        submit_login(browser, {"csrf": csrf, "email": ALICE[0], "password": "bad"})
    r = browser.get(f"/link/start?code={code}")       # user clicks the chat link again
    assert r.status_code == 303 and r.headers["location"] == "/link"
    r = _form(browser.get("/link"))
    assert csrf_from(r.text) == csrf and "3 sign-in attempts left" in r.text


def test_attempt_limit_ends_session_and_link_cannot_resume(client, browser, live, webui, sm, brain_auth):
    sign_in_browser(browser, webui, USER_A)
    code = chat_code(client)
    csrf = csrf_from(open_page(browser, code).text)
    for left in (4, 3, 2, 1):
        r = _form(submit_login(browser, {"csrf": csrf, "email": ALICE[0], "password": "bad"}))
        assert f"{left} sign-in attempt{'s' if left != 1 else ''} left" in r.text
    r = submit_login(browser, {"csrf": csrf, "email": ALICE[0], "password": "bad"})
    assert r.status_code == 429 and "Too many failed sign-in attempts" in r.text
    assert brain_auth.login_calls == 5
    # Session gone: correct password, the page and the old link are all refused.
    assert submit_login(browser, {"csrf": csrf, "email": ALICE[0], "password": ALICE[1]}).status_code == 400
    assert browser.get("/link").status_code == 400
    r = browser.get(f"/link/start?code={code}")
    assert r.status_code == 400 and "Link not valid" in r.text
    assert brain_auth.login_calls == 5 and not sm.is_authenticated(USER_A)


def test_expired_page_session_cannot_be_resumed(client, browser, live, webui, link_clock):
    sign_in_browser(browser, webui, USER_A)
    code = chat_code(client)
    csrf = csrf_from(open_page(browser, code).text)
    submit_login(browser, {"csrf": csrf, "email": ALICE[0], "password": "bad"})
    link_clock.advance(15 * 60 + 1)
    assert browser.get("/link").status_code == 400
    r = browser.get(f"/link/start?code={code}")
    assert r.status_code == 400 and "Link not valid" in r.text


def test_logout_then_reopening_link_is_refused(client, browser, live, webui):
    cookie = sign_in_browser(browser, webui, USER_A)
    code = chat_code(client)
    open_page(browser, code)
    webui.sign_out(cookie)                              # Open WebUI session ended
    r = browser.get(f"/link/start?code={code}")
    assert r.status_code == 401 and "Sign in to Open WebUI first" in r.text


def test_other_users_browser_cannot_resume_a_sign_in_page(client, browser, live, webui, sm):
    sign_in_browser(browser, webui, USER_A)
    code = chat_code(client, user=USER_A)
    csrf = csrf_from(open_page(browser, code).text)
    sign_in_browser(browser, webui, USER_B)            # same browser, now user B
    r = browser.get(f"/link/start?code={code}")
    assert r.status_code == 400 and "Link not valid" in r.text
    r = submit_login(browser, {"csrf": csrf, "email": BOB[0], "password": BOB[1]})
    assert r.status_code == 400 and not sm.is_authenticated(USER_B) and not sm.is_authenticated(USER_A)


def test_prefilled_identifier_is_escaped(client, browser, live, webui):
    page = _page(client, browser, webui)
    evil = '"><script>alert(1)</script>'
    r = _form(submit_login(browser, {"csrf": csrf_from(page.text), "email": evil, "password": "bad"}))
    assert "<script>alert(1)" not in r.text and "&quot;&gt;&lt;script&gt;" in r.text


def test_password_never_echoed_stored_or_logged(client, browser, live, webui, caplog):
    secret = "Sup3r-Secret-Wrong-Pw!"
    page = _page(client, browser, webui)
    sid = browser.cookies.get("cloudmr_link_sid")
    with caplog.at_level("DEBUG"):
        r = _form(submit_login(browser, {"csrf": csrf_from(page.text), "email": ALICE[0], "password": secret}))
    assert secret not in r.text and secret not in caplog.text
    session = live.pages.get(sid)
    assert secret not in repr(vars(session)) and "csrf=<redacted>" in repr(session)


def test_origin_null_is_still_rejected(client, browser, live, webui, brain_auth):
    page = _page(client, browser, webui)
    r = post_form(browser, "/link/login", {"csrf": csrf_from(page.text), "email": ALICE[0], "password": ALICE[1]},
                  origin="null")
    assert r.status_code == 403 and brain_auth.login_calls == 0


@pytest.mark.parametrize("email,password,status", [
    (ALICE[0], "wrong-password", "401"),
    ("nobody@example.invalid", "whatever", "404"),
])
def test_rejected_sign_in_logs_upstream_status_only(client, browser, live, webui, caplog, email, password, status):
    page = _page(client, browser, webui)
    with caplog.at_level("INFO"):
        r = submit_login(browser, {"csrf": csrf_from(page.text), "email": email, "password": password})
    assert "Incorrect email or password. Please try again." in r.text     # same message either way
    assert f"rejected sign-in: user={USER_A[:8]}... status={status}" in caplog.text
    assert email not in caplog.text and password not in caplog.text
