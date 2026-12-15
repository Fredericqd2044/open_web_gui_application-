"""Background-task filtering: only exact 'v1:' user chats may reach CloudMR."""

import json

import pytest

from conftest import USER_A, body, headers, link, reply_text
from request_classifier import (
    KNOWN_BACKGROUND_TASKS, RequestKind, classify_request,
)

URL = "/v1/chat/completions"


# ---- classifier unit tests ---------------------------------------------------

def test_normal_user_message_classified_as_chat():
    c = classify_request(["v1:"])
    assert c.kind is RequestKind.USER_CHAT and c.may_use_cloudmr


@pytest.mark.parametrize("task", sorted(KNOWN_BACKGROUND_TASKS))
def test_every_known_task_is_background(task):
    c = classify_request([f"v1:{task}"])
    assert c.kind is RequestKind.BACKGROUND and c.task == task
    assert not c.may_use_cloudmr


def test_unknown_future_task_is_background():
    c = classify_request(["v1:brand_new_generation"])
    assert c.kind is RequestKind.BACKGROUND and c.task == "unknown"
    assert not c.may_use_cloudmr


@pytest.mark.parametrize("values,reason", [
    ([], "missing_task_header"),
    (["v1:", "v1:"], "duplicate_task_header"),
    (["v1:", "v1:title_generation"], "duplicate_task_header"),
    ([""], "malformed_task_header"),                # template not rendered / prefix lost
    (["title_generation"], "malformed_task_header"),
    (["{{TASK}}"], "malformed_task_header"),
    (["v2:"], "malformed_task_header"),
    (["V1:"], "malformed_task_header"),
    (["v1:{{TASK}}"], "malformed_task_name"),       # placeholder not substituted
    (["v1: "], "malformed_task_name"),
    (["v1:Title_Generation"], "malformed_task_name"),
    (["v1:title generation"], "malformed_task_name"),
    (["v1:" + "a" * 65], "malformed_task_name"),
])
def test_missing_or_ambiguous_metadata_is_unclassified(values, reason):
    c = classify_request(values)
    assert c.kind is RequestKind.UNCLASSIFIED and c.reason == reason
    assert not c.may_use_cloudmr


# ---- end-to-end through the API ---------------------------------------------

def test_normal_user_message_creates_session(client, sm):
    link(sm)
    r = client.post(URL, json=body("hi"), headers=headers(task="v1:"))
    assert r.status_code == 200 and "Mock Mode" in reply_text(r)
    assert sm.session_count(USER_A) == 1


@pytest.mark.parametrize("task,expected", [
    ("title_generation", {}),
    ("follow_up_generation", {"follow_ups": []}),
    ("tags_generation", {"tags": []}),
    ("query_generation", {"queries": []}),
])
def test_json_background_tasks_get_harmless_reply_and_no_session(client, sm, task, expected):
    link(sm)
    r = client.post(URL, json=body("### Task: generate..."), headers=headers(task=f"v1:{task}"))
    assert r.status_code == 200
    assert json.loads(reply_text(r)) == expected
    assert sm.session_count() == 0


@pytest.mark.parametrize("task", sorted(KNOWN_BACKGROUND_TASKS) + ["future_task"])
def test_no_background_task_ever_creates_session(client, sm, task):
    link(sm)
    for stream in (False, True):
        r = client.post(URL, json=body(stream=stream), headers=headers(task=f"v1:{task}"))
        assert r.status_code == 200
        assert "Mock Mode" not in r.text
    assert sm.session_count() == 0


def test_background_task_unauthenticated_user_gets_no_auth_message(client, sm):
    r = client.post(URL, json=body(), headers=headers(task="v1:title_generation"))
    assert reply_text(r) == "{}"


def test_background_task_without_chat_id_is_fine(client, sm):
    """function_calling tasks carry no chat_id in Open WebUI."""
    link(sm)
    r = client.post(URL, json=body(), headers=headers(task="v1:function_calling", chat_id=None))
    assert r.status_code == 200 and reply_text(r) == ""
    assert sm.session_count() == 0


@pytest.mark.parametrize("task_headers", [
    [],                                      # header missing (connection not configured)
    [("X-CloudMR-Task", "")],
    [("X-CloudMR-Task", "v1:{{TASK}}")],
    [("X-CloudMR-Task", "v1:"), ("X-CloudMR-Task", "v1:")],
])
def test_unclassified_requests_fail_closed(client, sm, task_headers):
    link(sm)
    h = list(headers(task=None).items()) + task_headers
    r = client.post(URL, json=body(), headers=h)
    assert r.status_code == 400
    assert "could not be classified" in r.json()["detail"]
    assert sm.session_count() == 0


def test_auth_checked_before_classification(client, sm):
    r = client.post(URL, json=body(), headers=headers(api_key=None, task="v1:title_generation"))
    assert r.status_code == 401
