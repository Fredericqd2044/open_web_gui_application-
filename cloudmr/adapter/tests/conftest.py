"""Shared fixtures. Uses throwaway test secrets only, never the real .env."""

import os
import time
import uuid

# Must be set before `auth` is imported; load_dotenv() never overrides these.
os.environ["ADAPTER_API_KEY"] = "test-adapter-key-not-a-real-secret"
os.environ["FORWARD_USER_INFO_HEADER_JWT_SECRET"] = "test-jwt-secret-" + "x" * 48

import jwt  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import app_state  # noqa: E402
import main  # noqa: E402
from account_linking import AccountLinkService  # noqa: E402
from session_manager import SessionManager  # noqa: E402

API_KEY = os.environ["ADAPTER_API_KEY"]
JWT_SECRET = os.environ["FORWARD_USER_INFO_HEADER_JWT_SECRET"]

USER_A = "11111111-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
USER_B = "22222222-bbbb-4bbb-8bbb-bbbbbbbbbbbb"


class FakeClock:
    def __init__(self, now: float = 1_000_000.0):
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def make_jwt(sub=USER_A, secret=JWT_SECRET, alg="HS256", **overrides):
    now = int(time.time())
    claims = {
        "sub": sub, "email": "u@example.invalid", "name": "U", "role": "user",
        "iss": "open-webui", "iat": now, "exp": now + 300,
    }
    claims.update(overrides)
    claims = {k: v for k, v in claims.items() if v is not None}
    return jwt.encode(claims, secret, algorithm=alg)


def new_chat_id() -> str:
    return str(uuid.uuid4())


def headers(user=USER_A, chat_id="__new__", task="v1:", api_key=API_KEY, token="__make__"):
    h = {}
    if api_key is not None:
        h["Authorization"] = f"Bearer {api_key}"
    if token == "__make__":
        token = make_jwt(sub=user)
    if token is not None:
        h["X-OpenWebUI-User-Jwt"] = token
    if chat_id == "__new__":
        chat_id = new_chat_id()
    if chat_id is not None:
        h["X-OpenWebUI-Chat-Id"] = chat_id
    if task is not None:
        h["X-CloudMR-Task"] = task
    return h


def body(text="hello", stream=False):
    return {"model": "cloudmr-brain", "stream": stream,
            "messages": [{"role": "user", "content": text}]}


def link(sm, user=USER_A, account="acct-1", ttl=3600, clock=None):
    """Inject a mock CloudMR token (tests only)."""
    now = clock() if clock else time.time()
    sm.set_token(user, f"mock-token-for-{account}", now + ttl, account, cloudmr_user_id="cmr-test")


def reply_text(resp) -> str:
    return resp.json()["choices"][0]["message"]["content"]


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def sm(monkeypatch):
    """A fresh SessionManager (and a disabled link service) wired into the app."""
    manager = SessionManager()
    monkeypatch.setattr(app_state, "session_manager", manager)
    monkeypatch.setattr(app_state, "link_service", AccountLinkService(manager, None, None))
    return manager


@pytest.fixture
def client(sm):
    return TestClient(main.app)


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Fail any test that tries to make a real outbound HTTP request."""
    import httpx

    real_send = httpx.AsyncClient.send

    async def guarded(self, request, *args, **kwargs):
        if isinstance(getattr(self, "_transport", None), httpx.MockTransport):
            return await real_send(self, request, *args, **kwargs)
        raise AssertionError(f"Unexpected outbound request to {request.url.host}")

    monkeypatch.setattr(httpx.AsyncClient, "send", guarded)


# ---------------------------------------------------------------- linking

import re  # noqa: E402
from urllib.parse import urlencode  # noqa: E402

import link_app  # noqa: E402
from brain_client import BrainClient  # noqa: E402
from cognito_auth import CognitoIdTokenVerifier  # noqa: E402
from fakes import (  # noqa: E402
    BRAIN_URL, CLIENT_ID, POOL_ID, REGION, WEBUI_URL,
    FakeBrainAuth, FakeCognito, FakeWebUI,
)
from webui_identity import WebUIIdentityVerifier  # noqa: E402

LINK_ORIGIN = "http://127.0.0.1:8001"
CODE_RE = re.compile(r"/link/start\?code=([A-Za-z0-9_-]{43})")


@pytest.fixture
def cognito():
    return FakeCognito()


@pytest.fixture
def brain_auth(cognito):
    return FakeBrainAuth(cognito)


@pytest.fixture
def webui(monkeypatch):
    fake = FakeWebUI()
    monkeypatch.setattr(app_state, "webui_identity",
                        WebUIIdentityVerifier(WEBUI_URL, transport=fake.transport))
    return fake


@pytest.fixture
def link_clock():
    return FakeClock(time.time())


@pytest.fixture
def verifier(cognito):
    return CognitoIdTokenVerifier(REGION, POOL_ID, CLIENT_ID, transport=cognito.transport)


@pytest.fixture
def live(monkeypatch, sm, brain_auth, verifier, webui, link_clock):
    """Link service with mocked CloudMR auth, Cognito JWKS and Open WebUI."""
    return _live_service(monkeypatch, sm, brain_auth, verifier, link_clock, refresh_enabled=False)


@pytest.fixture
def live_refresh(monkeypatch, sm, brain_auth, verifier, webui, link_clock):
    """As `live`, with the (not yet used in production) refresh path enabled."""
    return _live_service(monkeypatch, sm, brain_auth, verifier, link_clock, refresh_enabled=True)


def _live_service(monkeypatch, sm, brain_auth, verifier, link_clock, refresh_enabled):
    service = AccountLinkService(
        sm, BrainClient(BRAIN_URL, transport=brain_auth.transport), verifier, clock=link_clock,
        refresh_enabled=refresh_enabled,
    )
    monkeypatch.setattr(app_state, "link_service", service)
    monkeypatch.setattr(app_state, "LINK_PUBLIC_ORIGIN", LINK_ORIGIN)
    return service


@pytest.fixture
def browser(webui, monkeypatch):
    """A browser on the linking page (Host 127.0.0.1:8001)."""
    monkeypatch.setattr(app_state, "LINK_PUBLIC_ORIGIN", LINK_ORIGIN)
    return TestClient(link_app.app, base_url=LINK_ORIGIN, follow_redirects=False)


def link_code_from(reply: str) -> str:
    match = CODE_RE.search(reply)
    assert match, "no linking URL in reply"
    return match.group(1)


def csrf_from(page_html: str) -> str:
    match = re.search(r"name=csrf value='([A-Za-z0-9_-]+)'", page_html)
    assert match, "no CSRF token on page"
    return match.group(1)


def submit_login(browser, data, **kw):
    """POST the sign-in form like a browser: a failed sign-in answers 303 back to
    /link (the form, same page session), which is followed; anything else is returned."""
    r = post_form(browser, "/link/login", data, **kw)
    if r.status_code == 303:
        assert r.headers["location"] == "/link"
        assert "cloudmr_link_sid" not in r.headers.get("set-cookie", "")   # same page session
        return browser.get("/link")
    return r


def post_form(browser, path, data, origin=LINK_ORIGIN, **extra_headers):
    h = {"Content-Type": "application/x-www-form-urlencoded", **extra_headers}
    if origin is not None:
        h["Origin"] = origin
    return browser.post(path, content=urlencode(data), headers=h)
