import json
import logging
import time
import uuid
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import StreamingResponse

from auth import verify_adapter_key, verify_webui_identity
from request_classifier import (
    CHAT_ID_HEADER,
    TASK_HEADER,
    RequestKind,
    background_reply,
    classify_request,
    validate_chat_id,
)
from account_linking import fingerprint
from brain_client import MAX_MESSAGE_CHARS, BrainAPIError
from cloudmr_uploads import describe_attachments, validate_message_id
from session_manager import StaleCredentialsError
import app_state


logger = logging.getLogger("uvicorn.error")

MODEL_ID = "cloudmr-brain"

# Set by the Open WebUI connection's custom headers as {{USER_MESSAGE_ID}}.
# Only selects which of the user's OWN finalized uploads (bound to that
# message by the browser) go to Brain; ownership is re-checked here.
USER_MESSAGE_ID_HEADER = "X-CloudMR-User-Message-Id"

# Real CloudMR Brain chat calls are off by default: app_state.agent_client
# exists only with CLOUDMR_BRAIN_CALLS_ENABLED=true and working CloudMR sign-in.
# The sign-in BrainClient still refuses /api/agent/chat. No job submission:
# this build never sends a submission approval.

MSG_AUTH_REQUIRED_TITLE = "CloudMR authentication is required."


def _link_url(user_id: str) -> str:
    """A fresh single-use linking URL bound to this verified user."""
    code = app_state.link_service.codes.create(user_id)
    return f"{app_state.LINK_PUBLIC_ORIGIN}/link/start?code={code}"


def auth_required_message(user_id: str) -> str:
    return (
        f"{MSG_AUTH_REQUIRED_TITLE}\n\n"
        "No CloudMR account is connected to your Open WebUI account, or the "
        "CloudMR sign-in has expired.\n\n"
        f"[Connect your CloudMR account]({_link_url(user_id)})\n\n"
        "The link opens a separate sign-in page. It works once, for 10 minutes, "
        "and only in this browser while you are signed in to Open WebUI. "
        "Never type your CloudMR password into this chat."
    )
MSG_CHAT_ID_REQUIRED = (
    "CloudMR requires a saved conversation.\n\n"
    "This request had no valid conversation ID (for example, a temporary "
    "chat). Start a regular, saved chat to use CloudMR."
)

# ------------------------------------------------------------- Brain chat

# Fixed texts for failures: never a backend message, token, URL or stack trace.
# A plain chat message carries no approval, so a failure never leaves a job behind.
MSG_EMPTY = "Please send your request as text."
MSG_TOO_LONG = f"That message is too long for CloudMR (at most {MAX_MESSAGE_CHARS} characters)."
MSG_AGENT_UNAVAILABLE = (
    "CloudMR Brain could not answer right now. Nothing was submitted. "
    "Please try again in a moment."
)
MSG_REJECTED = "CloudMR Brain could not process this request. Nothing was submitted."
MSG_APPROVAL_UNAVAILABLE = (
    "The agent prepared a job that needs your approval. Approving and submitting jobs "
    "is not available in this chat yet; nothing has been submitted."
)


def _inline(value) -> str:
    text = str(value if value is not None else "-").replace("`", "'").replace("\n", " ")
    return f"`{text[:120]}`"


def _job_id(value) -> str | None:
    try:
        return str(uuid.UUID(str(value)))
    except ValueError:
        return None


def render_agent_reply(response: dict) -> str:
    """The agent's message, plus its actions as plain text (no links, no approvals)."""
    notes, seen = [], set()
    for action in response.get("actions") or []:
        if not isinstance(action, dict) or not isinstance(action.get("payload"), dict):
            continue
        kind, payload = action.get("type"), action["payload"]
        job = _job_id(payload.get("jobId"))
        if kind == "open_job" and job and ("job", job) not in seen:
            seen.add(("job", job))
            notes.append(f"- Job {_inline(job)}")
        elif kind == "download_result" and job and ("dl", job) not in seen:
            seen.add(("dl", job))
            notes.append(f"- Results of job {_inline(job)} are available. Downloading from this "
                         "chat is not available yet; use the CloudMR app.")
        elif kind == "approve_submission" and "approval" not in seen:
            seen.add("approval")
            setup = payload.get("setup") if isinstance(payload.get("setup"), dict) else {}
            notes.append(f"- {MSG_APPROVAL_UNAVAILABLE} (signal {_inline(setup.get('signal'))}, "
                         f"noise {_inline(setup.get('noise'))}, alias {_inline(setup.get('alias'))})")
    text = response["message"].strip() or "(CloudMR Brain returned an empty answer.)"
    if notes:
        text += "\n\n---\n" + "\n".join(notes)
    return text


def _brain_message(message: str, attachments) -> str:
    """The user's text plus, when files are attached, the CloudMR file note."""
    if not attachments:
        return message
    note = describe_attachments(attachments)
    return f"{message.strip()}\n\n{note}" if message.strip() else note


async def _agent_reply(agent, context, user_id: str, message: str, attachments=()) -> str:
    uid = user_id[:8]
    if not message.strip() and not attachments:
        return MSG_EMPTY
    if len(message) > MAX_MESSAGE_CHARS:
        return MSG_TOO_LONG
    brain_message = _brain_message(message, attachments)
    if len(brain_message) > MAX_MESSAGE_CHARS:
        return MSG_TOO_LONG
    file_ids = [a.data_id for a in attachments] or None
    started = time.monotonic()
    try:
        response = await agent.chat(brain_message, context.token, context.session_id,
                                    file_ids=file_ids)
    except BrainAPIError as exc:
        logger.warning("brain chat failed: user=%s... session=%s... reason=%s seconds=%.1f",
                       uid, context.session_id[:8], exc.code, time.monotonic() - started)
        if exc.status_code == 401:
            # The backend refused the token: forget it (unless the user re-linked
            # meanwhile) and ask for a fresh sign-in.
            try:
                app_state.session_manager.logout(user_id, expected_epoch=context.epoch)
            except StaleCredentialsError:
                pass
            return auth_required_message(user_id)
        if exc.status_code in (400, 413):
            return MSG_REJECTED
        return MSG_AGENT_UNAVAILABLE
    logger.info(
        "brain chat: user=%s... session=%s... trace=%s status=%s seconds=%.1f tools=%s actions=%s",
        uid, context.session_id[:8], response.get("traceId"), response.get("status"),
        time.monotonic() - started,
        [(c.get("name"), c.get("status")) for c in response.get("toolCalls") or [] if isinstance(c, dict)],
        [a.get("type") for a in response.get("actions") or [] if isinstance(a, dict)],
    )
    return render_agent_reply(response)


@asynccontextmanager
async def lifespan(_app):
    app_state.log_startup_status(logger)
    yield


app = FastAPI(title="CloudMR WebUI Adapter", lifespan=lifespan)


@app.get("/")
def health_check():
    return {"status": "running"}


@app.get("/v1/models", dependencies=[Depends(verify_adapter_key)])
def list_models():
    return {
        "object": "list",
        "data": [
            {
                "id": MODEL_ID,
                "object": "model",
                "created": int(time.time()),
                "owned_by": "cloudmr",
            }
        ],
    }


async def _session_context(user_id: str, chat_id: str):
    sessions = app_state.session_manager
    try:
        return sessions.get_session_context(user_id, chat_id)
    except PermissionError:
        pass
    service = app_state.link_service
    if service.can_refresh(user_id) and await service.refresh(user_id):
        try:
            return sessions.get_session_context(user_id, chat_id)
        except PermissionError:
            return None
    return None


def _latest_user_text(messages: list) -> str:
    for msg in reversed(messages):
        if not isinstance(msg, dict) or msg.get("role") != "user":
            continue
        content = msg.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):  # multimodal: keep text parts only
            return " ".join(
                part.get("text", "")
                for part in content
                if isinstance(part, dict) and part.get("type") == "text"
                and isinstance(part.get("text"), str)
            )
        return ""
    return ""


async def _parse_body(request: Request) -> dict:
    try:
        body = await request.json()
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(status_code=400, detail="Request body must be valid JSON") from None
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Request body must be a JSON object")
    if not isinstance(body.get("messages"), list):
        raise HTTPException(status_code=400, detail="'messages' must be a list")
    if "stream" in body and not isinstance(body["stream"], bool):
        raise HTTPException(status_code=400, detail="'stream' must be a boolean")
    return body


def _completion_response(content: str, stream: bool):
    response_id = f"chatcmpl-{uuid.uuid4().hex}"
    created = int(time.time())

    if stream:
        def generate():
            chunk = {
                "id": response_id,
                "object": "chat.completion.chunk",
                "created": created,
                "model": MODEL_ID,
                "choices": [{
                    "index": 0,
                    "delta": {"role": "assistant", "content": content},
                    "finish_reason": None,
                }],
            }
            yield f"data: {json.dumps(chunk)}\n\n"
            chunk["choices"] = [{"index": 0, "delta": {}, "finish_reason": "stop"}]
            yield f"data: {json.dumps(chunk)}\n\n"
            yield "data: [DONE]\n\n"

        return StreamingResponse(generate(), media_type="text/event-stream")

    return {
        "id": response_id,
        "object": "chat.completion",
        "created": created,
        "model": MODEL_ID,
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": content},
            "finish_reason": "stop",
        }],
    }


@app.post("/v1/chat/completions")
async def chat_completions(
    request: Request,
    # Steps 1-2: adapter API key, then signed Open WebUI JWT.
    identity: dict = Depends(verify_webui_identity),
):
    # Step 3: verified user ID (from the JWT `sub`, never from a plain header).
    user_id = identity["user_id"]
    uid = user_id[:8]

    body = await _parse_body(request)
    stream = body.get("stream", False)

    # Steps 4-5: classify first, fail closed.
    classification = classify_request(request.headers.getlist(TASK_HEADER))

    if classification.kind is RequestKind.UNCLASSIFIED:
        logger.warning(
            "request rejected: user=%s... reason=%s", uid, classification.reason
        )
        raise HTTPException(
            status_code=400,
            detail=(
                "Request could not be classified (missing or invalid "
                f"{TASK_HEADER} header); CloudMR is disabled for it."
            ),
        )

    if classification.kind is RequestKind.BACKGROUND:
        logger.info(
            "background task answered locally: user=%s... task=%s",
            uid, classification.task,
        )
        return _completion_response(background_reply(classification.task), stream)

    if not classification.may_use_cloudmr:  # defensive: USER_CHAT only below
        raise HTTPException(status_code=400, detail="Request not eligible for CloudMR")

    chat_id = validate_chat_id(request.headers.getlist(CHAT_ID_HEADER))
    if chat_id is None:
        logger.info("user chat without valid chat ID: user=%s...", uid)
        return _completion_response(MSG_CHAT_ID_REQUIRED, stream)

    # Step 6: CloudMR authentication state, renewing an expired ID token
    # with the stored refresh token when possible.
    context = await _session_context(user_id, chat_id)
    if context is None:
        logger.info(
            "user chat, CloudMR not authenticated: user=%s... chat_id=%s", uid, chat_id
        )
        # Step 7: account-linking instructions (never asks for a password here).
        return _completion_response(auth_required_message(user_id), stream)

    # Step 8: the (user, account, chat) session, taken atomically with the token.
    agent = app_state.agent_client
    logger.info(
        "user chat: user=%s... chat_id=%s session=%s... cognito_sub=%s cloudmr_user_id=%s "
        "stream=%s brain_call=%s",
        uid, chat_id, context.session_id[:8], fingerprint(context.account_id),
        fingerprint(context.cloudmr_user_id), stream, "chat" if agent else "none",
    )

    user_message = _latest_user_text(body["messages"])

    # CloudMR files the user attached to THIS message (bound by the browser to
    # the user message ID). Only finalized uploads of this user AND of the
    # CloudMR account linked right now are returned.
    message_ids = request.headers.getlist(USER_MESSAGE_ID_HEADER)
    attachments = app_state.upload_store.attachments_for(
        user_id, (context.account_id, context.cloudmr_user_id),
        validate_message_id(message_ids[0]) if len(message_ids) == 1 else None,
    )
    if attachments:
        logger.info("user chat attachments: user=%s... files=%s",
                    uid, [a.data_id for a in attachments])

    # Step 9a: real CloudMR Brain chat (only when explicitly enabled).
    if agent is not None:
        reply = await _agent_reply(agent, context, user_id, user_message, attachments)
        return _completion_response(reply, stream)

    # Step 9b: authenticated mock response. CloudMR Brain is never contacted,
    # and nothing about the token or its claims is revealed.
    reply = (
        "Hello! I am CloudMR Brain (Mock Mode).\n\n"
        f"You asked: {user_message}\n\n"
        "Your CloudMR account is connected and a CloudMR session for this "
        "conversation is ready. No request was sent to CloudMR.\n\n"
        + (f"Attached CloudMR files: {', '.join(a.filename for a in attachments)}\n\n"
           if attachments else "")
        + f"[Manage CloudMR connection]({_link_url(user_id)})"
    )
    return _completion_response(reply, stream)
