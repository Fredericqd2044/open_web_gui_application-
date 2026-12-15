"""Real CloudMR Brain chat calls (POST /api/agent/chat), all against a mock backend.

Covers: off by default, the exact request (latest message only, fixed context,
the user's own token, a stable session ID), safe failure texts, actions shown as
plain text with no approval or download links, and log hygiene.
"""

import json
import logging

import httpx
import pytest

import app_state
import main
from brain_client import BrainClient
from conftest import USER_A, USER_B, body, headers, link, new_chat_id, reply_text
from fakes import BRAIN_URL
from session_manager import SessionManager, stable_session_id

URL = "/v1/chat/completions"
JOB = "b5f7304b-ec7a-4376-bb97-6fbe5e162a1d"


class FakeBrainChat:
    """POST /Prod/api/agent/chat shaped like functions/agent/chat.py."""

    def __init__(self):
        self.requests = []
        self.mode = "ok"          # ok | http_<code> | network | no_trace
        self.actions = []
        self.message = "You have 2 completed MR Optimum jobs."
        self.transport = httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        assert request.method == "POST" and request.url.path == "/Prod/api/agent/chat"
        self.requests.append({"auth": request.headers.get("authorization"),
                              "body": json.loads(request.content)})
        if self.mode == "network":
            raise httpx.ConnectError("down", request=request)
        if self.mode.startswith("http_"):
            code = int(self.mode[5:])
            return httpx.Response(code, json={"message": "brain_runtime_unavailable", "status": "failed",
                                              "traceId": "t", "citations": [], "actions": []})
        reply = {"message": self.message, "status": "complete", "traceId": "trace-1",
                 "citations": [], "actions": self.actions, "data": {}, "toolCalls": []}
        if self.mode == "no_trace":
            reply.pop("traceId")
        return httpx.Response(200, json=reply)


@pytest.fixture
def brain(monkeypatch):
    fake = FakeBrainChat()
    monkeypatch.setattr(app_state, "agent_client",
                        BrainClient(BRAIN_URL, transport=fake.transport, agent_calls_enabled=True))
    return fake


# ------------------------------------------------------------------ switch

def test_chat_calls_are_off_by_default(client, sm):
    assert app_state.agent_client is None and app_state.BRAIN_CALLS_ENABLED is False
    link(sm)
    assert "Mock Mode" in reply_text(client.post(URL, json=body(), headers=headers()))


def test_agent_client_needs_the_switch_and_working_sign_in(monkeypatch, live):
    from account_linking import AccountLinkService, CloudMRAuthConfig
    on = CloudMRAuthConfig(brain_calls_requested=True, api_base_url=BRAIN_URL)
    off = CloudMRAuthConfig(brain_calls_requested=False, api_base_url=BRAIN_URL)
    assert app_state.build_agent_client(off, live) is None
    assert app_state.build_agent_client(on, AccountLinkService(SessionManager(), None, None)) is None
    agent = app_state.build_agent_client(on, live)
    assert agent is not None and agent.agent_calls_enabled is True and agent.base_url == BRAIN_URL
    # The sign-in client itself still cannot chat.
    assert live._brain.agent_calls_enabled is False


# ----------------------------------------------------------------- request

def test_request_matches_the_backend_contract(client, sm, brain):
    link(sm)
    chat = new_chat_id()
    history = {"model": "cloudmr-brain", "stream": False, "messages": [
        {"role": "user", "content": "earlier question"},
        {"role": "assistant", "content": "earlier answer"},
        {"role": "user", "content": "is my job done?"}]}
    r = client.post(URL, json=history, headers=headers(chat_id=chat))
    assert r.status_code == 200 and reply_text(r) == brain.message
    (sent,) = brain.requests
    assert sent["auth"] == "Bearer mock-token-for-acct-1"     # the user's own ID token
    assert set(sent["body"]) == {"message", "sessionId", "context"}
    assert sent["body"]["message"] == "is my job done?"         # latest only: memory holds the rest
    assert sent["body"]["context"] == {"appId": "mroptimum", "page": "jobs", "jobId": None}
    assert sent["body"]["sessionId"] == stable_session_id(USER_A, "acct-1", "cmr-test", chat)


def test_session_id_is_stable_per_chat_and_across_restarts(client, sm, brain, monkeypatch):
    link(sm)
    chat_1, chat_2 = new_chat_id(), new_chat_id()
    for chat in (chat_1, chat_1, chat_2):
        client.post(URL, json=body(), headers=headers(chat_id=chat))
    ids = [r["body"]["sessionId"] for r in brain.requests]
    assert ids[0] == ids[1] != ids[2]

    restarted = SessionManager()                    # adapter restart: memory state lost
    monkeypatch.setattr(app_state, "session_manager", restarted)
    link(restarted)                                 # the user links the same account again
    client.post(URL, json=body(), headers=headers(chat_id=chat_1))
    assert brain.requests[-1]["body"]["sessionId"] == ids[0]


def test_users_and_accounts_never_share_a_session(client, sm, brain):
    link(sm, user=USER_A, account="acct-a")
    link(sm, user=USER_B, account="acct-b")
    chat = new_chat_id()
    client.post(URL, json=body(), headers=headers(user=USER_A, chat_id=chat))
    client.post(URL, json=body(), headers=headers(user=USER_B, chat_id=chat))
    first, second = (r["body"]["sessionId"] for r in brain.requests)
    assert first != second
    assert [r["auth"] for r in brain.requests] == ["Bearer mock-token-for-acct-a",
                                                   "Bearer mock-token-for-acct-b"]


def test_streaming_reply(client, sm, brain):
    link(sm)
    r = client.post(URL, json=body(stream=True), headers=headers())
    chunks = [json.loads(line[6:]) for line in r.text.splitlines()
              if line.startswith("data: {")]
    assert chunks[0]["choices"][0]["delta"]["content"] == brain.message


def test_background_tasks_never_reach_the_backend(client, sm, brain):
    link(sm)
    r = client.post(URL, json=body(), headers=headers(task="v1:title_generation"))
    assert r.status_code == 200 and brain.requests == []


# ---------------------------------------------------------------- failures

@pytest.mark.parametrize("mode,expected", [
    ("http_503", main.MSG_AGENT_UNAVAILABLE),
    ("http_502", main.MSG_AGENT_UNAVAILABLE),
    ("http_504", main.MSG_AGENT_UNAVAILABLE),
    ("network", main.MSG_AGENT_UNAVAILABLE),
    ("no_trace", main.MSG_AGENT_UNAVAILABLE),
    ("http_400", main.MSG_REJECTED),
    ("http_413", main.MSG_REJECTED),
])
def test_failures_give_fixed_safe_text_and_are_not_retried(client, sm, brain, mode, expected):
    link(sm)
    brain.mode = mode
    r = client.post(URL, json=body(), headers=headers())
    assert r.status_code == 200 and reply_text(r) == expected
    assert len(brain.requests) == 1
    assert "brain_runtime_unavailable" not in r.text


def test_backend_401_forgets_the_token_and_asks_to_reconnect(client, sm, brain):
    link(sm)
    brain.mode = "http_401"
    text = reply_text(client.post(URL, json=body(), headers=headers()))
    assert main.MSG_AUTH_REQUIRED_TITLE in text and "/link/start?code=" in text
    assert not sm.is_authenticated(USER_A)


def test_overlong_and_empty_messages_are_not_sent(client, sm, brain):
    link(sm)
    text = reply_text(client.post(URL, json=body("x" * 8001), headers=headers()))
    assert text == main.MSG_TOO_LONG
    image_only = {"model": "cloudmr-brain", "messages": [
        {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:,"}}]}]}
    assert reply_text(client.post(URL, json=image_only, headers=headers())) == main.MSG_EMPTY
    assert brain.requests == []


# ----------------------------------------------------------------- actions

def test_actions_are_plain_text_and_never_approve(client, sm, brain):
    link(sm)
    brain.actions = [
        {"type": "open_job", "payload": {"jobId": JOB}},
        {"type": "open_job", "payload": {"jobId": JOB}},
        {"type": "download_result", "payload": {"jobId": JOB, "appId": "mroptimum",
                                                "kind": "results", "autoDownload": True}},
        {"type": "approve_submission", "payload": {
            "action": "submit_mroptimum_job", "computingUnitId": None, "setupRevision": None,
            "setup": {"signal": "Sig`nal.dat", "noise": "Noise.dat", "alias": "stg-snr-1"}}},
        {"type": "open_job", "payload": {"jobId": "not-a-uuid"}},
    ]
    text = reply_text(client.post(URL, json=body("prepare it"), headers=headers()))
    assert text.startswith(brain.message)
    assert text.count(f"`{JOB}`") == 2                  # one job line + one results line
    assert main.MSG_APPROVAL_UNAVAILABLE in text and "`Sig'nal.dat`" in text
    assert "](" not in text and "http" not in text      # no links of any kind
    assert "not-a-uuid" not in text
    assert all("submissionApproval" not in json.dumps(r["body"]) for r in brain.requests)


def test_render_ignores_malformed_actions():
    reply = {"message": "ok", "status": "complete", "traceId": "t",
             "actions": [None, "x", {"type": "open_job"}, {"type": "download_result", "payload": {}}]}
    assert main.render_agent_reply(reply) == "ok"


# -------------------------------------------------------------------- logs

def test_logs_hold_no_message_token_or_session(client, sm, brain, caplog):
    link(sm, account="acct-secret")
    caplog.set_level(logging.DEBUG)
    chat = new_chat_id()
    client.post(URL, json=body("my secret research question"), headers=headers(chat_id=chat))
    session_id = brain.requests[0]["body"]["sessionId"]
    for forbidden in ("my secret research question", "mock-token-for-acct-secret", session_id,
                      brain.message):
        assert forbidden not in caplog.text
    assert "trace=trace-1" in caplog.text and "status=complete" in caplog.text
