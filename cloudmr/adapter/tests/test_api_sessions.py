"""Session mapping through the HTTP API (verified user ID x chat ID)."""

import re

from conftest import USER_A, USER_B, body, headers, link, new_chat_id

URL = "/v1/chat/completions"


def _session_ids(sm):
    return {k: v.session_id for k, v in sm._sessions.items()}


def test_same_user_same_chat_reuses_session(client, sm):
    link(sm)
    chat = new_chat_id()
    for _ in range(3):
        assert client.post(URL, json=body(), headers=headers(chat_id=chat)).status_code == 200
    assert sm.session_count(USER_A) == 1


def test_same_user_different_chats_get_different_sessions(client, sm):
    link(sm)
    client.post(URL, json=body(), headers=headers(chat_id=new_chat_id()))
    client.post(URL, json=body(), headers=headers(chat_id=new_chat_id()))
    ids = list(_session_ids(sm).values())
    assert len(ids) == 2 and ids[0] != ids[1]


def test_different_users_same_chat_id_never_share(client, sm):
    link(sm, user=USER_A, account="acct-a")
    link(sm, user=USER_B, account="acct-b")
    chat = new_chat_id()
    client.post(URL, json=body(), headers=headers(user=USER_A, chat_id=chat))
    client.post(URL, json=body(), headers=headers(user=USER_B, chat_id=chat))
    sessions = _session_ids(sm)
    assert len(sessions) == 2
    assert len(set(sessions.values())) == 2
    assert {k[0] for k in sessions} == {USER_A, USER_B}


def test_response_and_logs_never_contain_token_or_full_session(client, sm, caplog):
    link(sm, account="acct-secret")
    caplog.set_level("DEBUG")
    r = client.post(URL, json=body(), headers=headers())
    (session_id,) = _session_ids(sm).values()
    for text in (r.text, caplog.text):
        assert "mock-token-for-acct-secret" not in text
        assert session_id not in text
        assert not re.search(r"eyJ[A-Za-z0-9_-]{10,}\.", text)
