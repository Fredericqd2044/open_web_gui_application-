"""Authentication and request-flow tests for /v1/chat/completions."""

import time

import jwt
import pytest

import main
from conftest import (
    USER_A, body, headers, link, make_jwt, new_chat_id, reply_text,
)

URL = "/v1/chat/completions"


def test_valid_key_jwt_and_linked_account_gets_mock_reply(client, sm):
    link(sm)
    r = client.post(URL, json=body("list my jobs"), headers=headers())
    assert r.status_code == 200
    text = reply_text(r)
    assert "Mock Mode" in text and "list my jobs" in text
    assert sm.session_count(USER_A) == 1


@pytest.mark.parametrize("api_key", [None, "wrong-key", ""])
def test_missing_or_invalid_api_key(client, sm, api_key):
    link(sm)
    r = client.post(URL, json=body(), headers=headers(api_key=api_key))
    assert r.status_code == 401
    assert sm.session_count() == 0


def _forged_none_alg():
    now = int(time.time())
    return jwt.encode({"sub": USER_A, "iss": "open-webui", "iat": now, "exp": now + 300},
                      None, algorithm="none")


@pytest.mark.parametrize("token", [
    None,                                                      # missing
    "",                                                        # empty
    "not.a.jwt",                                               # garbage
    make_jwt(secret="forged-secret-" + "y" * 50),              # forged signature
    make_jwt(iat=int(time.time()) - 900, exp=int(time.time()) - 600),  # expired
    make_jwt(iss="someone-else"),                              # wrong issuer
    make_jwt(sub=None),                                        # missing sub
    make_jwt(sub="   "),                                       # blank sub
    make_jwt(exp=None),                                        # missing exp
    make_jwt(alg="HS512"),                                     # unexpected alg
    _forged_none_alg(),                                        # alg=none
])
def test_missing_expired_or_forged_jwt(client, sm, token):
    link(sm)
    r = client.post(URL, json=body(), headers=headers(token=token))
    assert r.status_code == 401
    assert sm.session_count() == 0


def test_identity_comes_from_jwt_not_plain_headers(client, sm):
    """A spoofed X-OpenWebUI-User-Id header must not change the identity."""
    link(sm, user=USER_A)
    h = headers(user="33333333-cccc-4ccc-8ccc-cccccccccccc")
    h["X-OpenWebUI-User-Id"] = USER_A
    r = client.post(URL, json=body(), headers=h)
    assert r.status_code == 200
    assert main.MSG_AUTH_REQUIRED_TITLE in reply_text(r)
    assert sm.session_count() == 0


@pytest.mark.parametrize("chat_id", [
    None,
    "",
    "local:abc123",                                  # temporary chat
    "channel:abc",                                   # channel
    "not-a-uuid",
    "7018D5B0-342D-4583-9ED7-FABB534FFCE2",          # non-canonical (upper case)
    "{7018d5b0-342d-4583-9ed7-fabb534ffce2}",        # non-canonical braces
    "7018d5b0342d45839ed7fabb534ffce2",              # non-canonical, no hyphens
    "x" * 5000,
])
def test_missing_or_invalid_chat_id_creates_no_session(client, sm, chat_id):
    link(sm)
    r = client.post(URL, json=body(), headers=headers(chat_id=chat_id))
    assert r.status_code == 200
    assert reply_text(r) == main.MSG_CHAT_ID_REQUIRED
    assert sm.session_count() == 0


def test_duplicate_chat_id_headers_rejected(client, sm):
    link(sm)
    h = list(headers(chat_id=None).items())
    h += [("X-OpenWebUI-Chat-Id", new_chat_id()), ("X-OpenWebUI-Chat-Id", new_chat_id())]
    r = client.post(URL, json=body(), headers=h)
    assert reply_text(r) == main.MSG_CHAT_ID_REQUIRED
    assert sm.session_count() == 0


def test_unauthenticated_cloudmr_user_gets_clear_message(client, sm):
    r = client.post(URL, json=body(), headers=headers())
    assert r.status_code == 200
    text = reply_text(r)
    assert main.MSG_AUTH_REQUIRED_TITLE in text
    assert "CloudMR authentication is required" in text
    assert sm.session_count() == 0


def test_unauthenticated_message_streaming(client, sm):
    r = client.post(URL, json=body(stream=True), headers=headers())
    assert r.status_code == 200
    assert "CloudMR authentication is required" in r.text
    assert r.text.rstrip().endswith("data: [DONE]")


def test_expired_cloudmr_token_treated_as_unauthenticated(client, sm):
    link(sm, ttl=3600)
    sm._tokens[USER_A].expires_at = time.time() + 10  # inside the 30 s margin
    r = client.post(URL, json=body(), headers=headers())
    assert main.MSG_AUTH_REQUIRED_TITLE in reply_text(r)
    assert sm.session_count() == 0
