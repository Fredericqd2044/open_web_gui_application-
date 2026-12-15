"""Refresh via the existing /api/auth/refresh (mocked).

Production keeps refresh DISABLED for now (CLOUDMR_TOKEN_REFRESH_ENABLED
unset) until a backend issue, reported to the CloudMR team, is fixed. These tests
keep the implementation verified for when it is enabled; the disabled policy
is tested in test_live_auth_policy.py.
"""

import asyncio
import time

import pytest

import main
from conftest import USER_A, body, headers, reply_text
from session_manager import REFRESH_TOKEN_MAX_AGE_SECONDS

URL = "/v1/chat/completions"
ALICE = ("alice@example.invalid", "correct-horse-A1", "sub-alice-0001")


@pytest.fixture
def live(live_refresh):
    return live_refresh


def linked(live):
    asyncio.run(live.link_with_password(USER_A, *ALICE[:2]))


def expire_id_token(sm):
    sm._tokens[USER_A].expires_at = time.time() - 1


def test_expired_id_token_is_refreshed_and_session_kept(client, live, sm, brain_auth):
    linked(live)
    chat = headers()["X-OpenWebUI-Chat-Id"]
    client.post(URL, json=body(), headers=headers(chat_id=chat))
    before = dict(sm._sessions)
    old_refresh = sm._tokens[USER_A].refresh_token
    expire_id_token(sm)

    r = client.post(URL, json=body(), headers=headers(chat_id=chat))
    assert "account is connected" in reply_text(r)
    assert brain_auth.refresh_calls == 1
    assert sm._tokens[USER_A].refresh_token == old_refresh          # not rotated: kept
    assert {k: v.session_id for k, v in sm._sessions.items()} == {k: v.session_id for k, v in before.items()}


def test_rotated_refresh_token_replaces_old(live, sm, brain_auth):
    linked(live)
    old = sm._tokens[USER_A].refresh_token
    brain_auth.refresh_mode = "rotate"
    expire_id_token(sm)
    assert asyncio.run(live.refresh(USER_A)) is True
    assert sm._tokens[USER_A].refresh_token not in (None, old)


def test_rejected_refresh_token_unlinks(client, live, sm, brain_auth):
    linked(live)
    brain_auth.refresh_mode = "rejected"
    expire_id_token(sm)
    r = client.post(URL, json=body(), headers=headers())
    assert main.MSG_AUTH_REQUIRED_TITLE in reply_text(r)
    assert USER_A not in sm._tokens and sm.session_count(USER_A) == 0


def test_refresh_returning_another_account_is_refused(live, sm, brain_auth):
    linked(live)
    brain_auth.refresh_mode = "other_sub"
    expire_id_token(sm)
    assert asyncio.run(live.refresh(USER_A)) is False
    assert USER_A not in sm._tokens


def test_refresh_network_failure_keeps_link_but_not_authenticated(live, sm, brain_auth):
    linked(live)
    brain_auth.refresh_mode = "network"
    expire_id_token(sm)
    assert asyncio.run(live.refresh(USER_A)) is False
    assert not sm.is_authenticated(USER_A) and USER_A in sm._tokens   # retry possible later


def test_refresh_with_bad_signature_is_refused(live, sm, brain_auth):
    linked(live)
    expire_id_token(sm)
    brain_auth.refresh_mode = "forged"
    assert asyncio.run(live.refresh(USER_A)) is False
    assert not sm.is_authenticated(USER_A)


def test_logout_during_refresh_is_not_undone(live, sm, brain_auth):
    linked(live)
    expire_id_token(sm)

    async def scenario():
        brain_auth.gate = asyncio.Event()
        task = asyncio.create_task(live.refresh(USER_A))
        await asyncio.sleep(0.05)
        live.unlink(USER_A)
        brain_auth.gate.set()
        return await task

    assert asyncio.run(scenario()) is False
    assert USER_A not in sm._tokens


def test_no_refresh_after_max_age(live, sm, brain_auth):
    linked(live)
    sm._tokens[USER_A].linked_at -= REFRESH_TOKEN_MAX_AGE_SECONDS + 1
    expire_id_token(sm)
    assert not live.can_refresh(USER_A)
    assert asyncio.run(live.refresh(USER_A)) is False and brain_auth.refresh_calls == 0
    assert sm.cleanup_expired()[0] == 1


def test_disabled_service_never_refreshes(sm):
    from account_linking import AccountLinkService
    service = AccountLinkService(sm, None, None)
    sm.set_token(USER_A, "t", time.time() + 3600, "acct", refresh_token="r", cloudmr_user_id="cmr-test")
    assert not service.can_refresh(USER_A)
    assert asyncio.run(service.refresh(USER_A)) is False
