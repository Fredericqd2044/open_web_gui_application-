"""OpenAI-compatible API surface."""

import json

import pytest

from conftest import API_KEY, body, headers, link

URL = "/v1/chat/completions"


def test_health(client):
    assert client.get("/").json() == {"status": "running"}


def test_model_discovery(client):
    r = client.get("/v1/models", headers={"Authorization": f"Bearer {API_KEY}"})
    assert r.status_code == 200
    assert [m["id"] for m in r.json()["data"]] == ["cloudmr-brain"]


@pytest.mark.parametrize("auth", [None, "Bearer wrong"])
def test_model_discovery_requires_key(client, auth):
    h = {"Authorization": auth} if auth else {}
    assert client.get("/v1/models", headers=h).status_code == 401


def test_non_streaming_format(client, sm):
    link(sm)
    r = client.post(URL, json=body(), headers=headers())
    data = r.json()
    assert r.status_code == 200 and data["object"] == "chat.completion"
    assert data["model"] == "cloudmr-brain" and data["id"].startswith("chatcmpl-")
    choice = data["choices"][0]
    assert choice["message"]["role"] == "assistant" and choice["finish_reason"] == "stop"


def test_streaming_format(client, sm):
    link(sm)
    r = client.post(URL, json=body(stream=True), headers=headers())
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream")
    events = [line[6:] for line in r.text.splitlines() if line.startswith("data: ")]
    assert events[-1] == "[DONE]"
    chunks = [json.loads(e) for e in events[:-1]]
    assert all(c["object"] == "chat.completion.chunk" for c in chunks)
    assert chunks[0]["choices"][0]["delta"]["role"] == "assistant"
    assert "Mock Mode" in chunks[0]["choices"][0]["delta"]["content"]
    assert chunks[-1]["choices"][0]["finish_reason"] == "stop"


def test_multimodal_content_text_extracted(client, sm):
    link(sm)
    b = {"messages": [{"role": "user", "content": [
        {"type": "text", "text": "describe"}, {"type": "image_url", "image_url": {"url": "data:x"}}]}]}
    r = client.post(URL, json=b, headers=headers())
    assert "You asked: describe" in r.json()["choices"][0]["message"]["content"]


def test_messages_without_role_do_not_crash(client, sm):
    link(sm)
    b = {"messages": [{"content": "x"}, "junk", {"role": "user", "content": None}]}
    assert client.post(URL, json=b, headers=headers()).status_code == 200


@pytest.mark.parametrize("raw", [
    b"not json", b"[1,2,3]", b'"string"', b"{}", b'{"messages": "x"}',
    b'{"messages": [], "stream": "yes"}', b"\xff\xfe",
])
def test_malformed_requests_return_400(client, sm, raw):
    link(sm)
    h = {**headers(), "Content-Type": "application/json"}
    r = client.post(URL, content=raw, headers=h)
    assert r.status_code == 400
    assert sm.session_count() == 0


def test_malformed_body_still_requires_auth_first(client):
    r = client.post(URL, content=b"not json", headers={"Content-Type": "application/json"})
    assert r.status_code == 401
