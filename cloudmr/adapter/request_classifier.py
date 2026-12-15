"""Fail-closed classification of Open WebUI requests.

Open WebUI sends many internal model requests (titles, tags, follow-ups,
search queries, ...) to the same model as the user's chat. They carry the
parent chat's ID, so the chat ID alone cannot tell them apart.

The Open WebUI connection for this adapter is configured with the custom
header template

    X-CloudMR-Task: v1:{{TASK}}

which Open WebUI renders from the request's server-side `metadata.task`:
  * user chat message      -> "v1:"            (metadata has no task)
  * background task        -> "v1:<task name>" (e.g. "v1:title_generation")

Verified against the running Open WebUI build (utils/headers.py,
constants.TASKS). Only an exact "v1:" is a user chat. Anything else --
missing header, wrong prefix, duplicated header, odd characters -- is
UNCLASSIFIED and must never reach CloudMR.
"""

import re
import uuid
from dataclasses import dataclass
from enum import Enum


TASK_HEADER = "X-CloudMR-Task"
TASK_HEADER_PREFIX = "v1:"
CHAT_ID_HEADER = "X-OpenWebUI-Chat-Id"

# Values of open_webui.constants.TASKS in the running Open WebUI image.
KNOWN_BACKGROUND_TASKS = frozenset({
    "title_generation",
    "follow_up_generation",
    "tags_generation",
    "emoji_generation",
    "query_generation",
    "image_prompt_generation",
    "autocomplete_generation",
    "function_calling",
    "moa_response_generation",
})

_TASK_NAME_RE = re.compile(r"[a-z][a-z0-9_]{0,63}")


class RequestKind(Enum):
    USER_CHAT = "user_chat"
    BACKGROUND = "background"
    UNCLASSIFIED = "unclassified"


@dataclass(frozen=True)
class Classification:
    kind: RequestKind
    task: str | None = None      # background task name ("unknown" if unrecognised)
    reason: str | None = None    # why a request is unclassified

    @property
    def may_use_cloudmr(self) -> bool:
        """The single gate for any CloudMR session / Brain / job activity."""
        return self.kind is RequestKind.USER_CHAT


def classify_request(header_values: list[str]) -> Classification:
    """Classify from all values of the X-CloudMR-Task header."""
    if len(header_values) == 0:
        return Classification(RequestKind.UNCLASSIFIED, reason="missing_task_header")
    if len(header_values) > 1:
        return Classification(RequestKind.UNCLASSIFIED, reason="duplicate_task_header")

    raw = header_values[0]
    if not raw.startswith(TASK_HEADER_PREFIX):
        return Classification(RequestKind.UNCLASSIFIED, reason="malformed_task_header")

    task = raw[len(TASK_HEADER_PREFIX):]
    if task == "":
        return Classification(RequestKind.USER_CHAT)

    if not _TASK_NAME_RE.fullmatch(task):
        return Classification(RequestKind.UNCLASSIFIED, reason="malformed_task_name")

    if task in KNOWN_BACKGROUND_TASKS:
        return Classification(RequestKind.BACKGROUND, task=task)

    # A task Open WebUI added in a newer version: still internal, never CloudMR.
    return Classification(RequestKind.BACKGROUND, task="unknown")


def validate_chat_id(header_values: list[str]) -> str | None:
    """Return the chat ID only if it is a single canonical UUID (a saved chat).

    Temporary ("local:...") and channel ("channel:...") chats, missing,
    duplicated or malformed IDs all return None and must not create sessions.
    """
    if len(header_values) != 1:
        return None
    value = header_values[0]
    try:
        parsed = uuid.UUID(value)
    except (ValueError, AttributeError, TypeError):
        return None
    if str(parsed) != value:
        return None
    return value


# Harmless replies for Open WebUI background tasks, in the formats its
# parsers accept. They never contain CloudMR data.
_BACKGROUND_REPLIES = {
    # No "title" key -> Open WebUI falls back to the user's first message.
    "title_generation": "{}",
    "follow_up_generation": '{"follow_ups": []}',
    "tags_generation": '{"tags": []}',
    "query_generation": '{"queries": []}',
}


def background_reply(task: str | None) -> str:
    return _BACKGROUND_REPLIES.get(task or "", "")
