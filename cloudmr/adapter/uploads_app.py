"""Browser API for .dat attachments uploaded to CloudMR (see cloudmr_uploads.py).

Served by server.py on an internal port (Docker network only). The browser
reaches it through the same-origin gateway in front of Open WebUI, under
/cloudmr-api/uploads, so no CORS is involved.

Authentication
  * `Authorization: Bearer <Open WebUI session token>` only, the same token
    Open WebUI's own frontend sends. Open WebUI itself validates it (the same
    check as the linking page). Cookies are ignored, so a cross-site page
    cannot trigger these calls with the browser's ambient credentials (CSRF).
  * The CloudMR token is the one linked to that Open WebUI user in this
    process; it never leaves the adapter.
  * The Host must be the configured Open WebUI public host, and any Origin
    must be that origin.

Errors are {"error": {"code", "message"}} with fixed, user-safe texts.
"""

import functools
import logging

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

import app_state
from brain_client import BrainAPIError
from cloudmr_uploads import (
    ALLOWED_EXTENSIONS,
    CANCELLED,
    COMPLETED,
    FAILED,
    FINALIZED,
    INITIATED,
    PART_SIZE,
    UploadError,
    normalize_parts,
    validate_filename,
    validate_md5,
    validate_size,
    verify_initiate_response,
    verify_listed,
)
from session_manager import StaleCredentialsError, UserContext
from webui_identity import IdentityUnavailable


logger = logging.getLogger("uvicorn.error")

PREFIX = "/cloudmr-api/uploads"
MAX_BODY_BYTES = 256 * 1024
UPLOAD_CONTENT_TYPE = "application/octet-stream"

SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}

app = FastAPI(title="CloudMR uploads", docs_url=None, redoc_url=None, openapi_url=None)


def _error(code: str, message: str, status: int, **extra) -> JSONResponse:
    return JSONResponse({"error": {"code": code, "message": message, **extra}}, status_code=status)


def _from_upload_error(exc: UploadError) -> JSONResponse:
    return _error(exc.code, exc.message, exc.status)


@app.middleware("http")
async def guard(request: Request, call_next):
    public_origin = app_state.OPEN_WEBUI_PUBLIC_URL
    origin = request.headers.get("origin")
    length = request.headers.get("content-length")
    if not request.url.path.startswith(PREFIX):
        response = _error("not_found", "Not found.", 404)
    elif request.headers.get("host") != public_origin.split("://", 1)[1]:
        response = _error("invalid_host", "Invalid host.", 400)        # DNS rebinding
    elif origin is not None and origin != public_origin:
        response = _error("invalid_origin", "Invalid origin.", 403)
    elif length is not None and (not length.isdigit() or int(length) > MAX_BODY_BYTES):
        response = _error("body_too_large", "Request too large.", 413)
    else:
        response = await call_next(request)
    for name, value in SECURITY_HEADERS.items():
        response.headers[name] = value
    return response


# ------------------------------------------------------------------ helpers

class _Refusal(Exception):
    def __init__(self, response: Response):
        self.response = response


async def _open_webui_user(request: Request) -> str:
    """The Open WebUI user of the Bearer session token (validated by Open WebUI)."""
    header = request.headers.get("authorization", "")
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise _Refusal(_error("not_signed_in", "Please sign in to Open WebUI again.", 401))
    try:
        user_id = await app_state.webui_identity.user_id_for_session(token.strip())
    except IdentityUnavailable:
        raise _Refusal(_error("open_webui_unavailable",
                              "Could not verify your Open WebUI session. Please try again.", 503)) from None
    if user_id is None:
        raise _Refusal(_error("not_signed_in", "Please sign in to Open WebUI again.", 401))
    return user_id


def _link_url(user_id: str) -> str:
    code = app_state.link_service.codes.create(user_id)
    return f"{app_state.LINK_PUBLIC_ORIGIN}/link/start?code={code}"


def _auth_required(user_id: str) -> JSONResponse:
    return _error(
        "cloudmr_auth_required",
        "Connect your CloudMR account to upload .dat files.",
        403,
        linkUrl=_link_url(user_id),
    )


async def _cloudmr_context(user_id: str) -> UserContext:
    """The user's CloudMR credentials, renewing an expired token if possible."""
    sessions = app_state.session_manager
    try:
        return sessions.get_user_context(user_id)
    except PermissionError:
        pass
    service = app_state.link_service
    if service.can_refresh(user_id) and await service.refresh(user_id):
        try:
            return sessions.get_user_context(user_id)
        except PermissionError:
            pass
    raise _Refusal(_auth_required(user_id))


def _require_enabled() -> None:
    if app_state.upload_client is None:
        raise _Refusal(_error(
            "uploads_disabled",
            "Uploading .dat files to CloudMR is not enabled on this server.",
            503,
        ))


async def _json_object(request: Request) -> dict:
    try:
        body = await request.json()
    except (ValueError, UnicodeDecodeError):
        body = None
    if not isinstance(body, dict):
        raise _Refusal(_error("invalid_request", "Request body must be a JSON object.", 400))
    return body


def _backend_failure(exc: BrainAPIError, user_id: str, ctx: UserContext, step: str) -> JSONResponse:
    logger.warning("cloudmr upload %s failed: user=%s... reason=%s", step, user_id[:8], exc.code)
    if exc.status_code == 401:
        # CloudMR refused the token: forget it (unless re-linked meanwhile).
        try:
            app_state.session_manager.logout(user_id, expected_epoch=ctx.epoch)
        except StaleCredentialsError:
            pass
        return _auth_required(user_id)
    if exc.status_code in (400, 403, 404, 413):
        return _error("cloudmr_rejected", "CloudMR refused the upload.", 502)
    return _error("cloudmr_unavailable", "CloudMR is not reachable right now. Please try again.", 502)


def _route(handler):
    """Turn _Refusal / UploadError into responses (keeps handlers linear)."""
    @functools.wraps(handler)        # FastAPI reads the handler's signature
    async def wrapper(*args, **kwargs):
        try:
            return await handler(*args, **kwargs)
        except _Refusal as refusal:
            return refusal.response
        except UploadError as exc:
            return _from_upload_error(exc)
    return wrapper


# ------------------------------------------------------------------- routes

@app.get(f"{PREFIX}/status")
@_route
async def upload_status(request: Request):
    """Whether .dat uploads are available to this user right now."""
    user_id = await _open_webui_user(request)
    enabled = app_state.upload_client is not None
    linked = enabled and app_state.session_manager.is_authenticated(user_id)
    body = {
        "enabled": enabled,
        "linked": linked,
        "app": app_state.UPLOAD_CLOUDAPP_NAME,
        "maxBytes": app_state.UPLOAD_MAX_BYTES,
        "partSize": PART_SIZE,
        "extensions": list(ALLOWED_EXTENSIONS),
    }
    if enabled and not linked:
        body["linkUrl"] = _link_url(user_id)
    return body


@app.post(PREFIX)
@_route
async def initiate_upload(request: Request):
    """Register the file in CloudMR and return presigned part URLs."""
    user_id = await _open_webui_user(request)
    _require_enabled()
    body = await _json_object(request)
    filename = validate_filename(body.get("name"))
    size = validate_size(body.get("size"), app_state.UPLOAD_MAX_BYTES)
    md5 = validate_md5(body.get("md5"))
    ctx = await _cloudmr_context(user_id)
    app_name = app_state.UPLOAD_CLOUDAPP_NAME

    try:
        response = await app_state.upload_client.upload_initiate(
            ctx.token, filename=filename, filetype=UPLOAD_CONTENT_TYPE, filesize=size,
            filemd5=md5, cloudapp_name=app_name,
        )
    except BrainAPIError as exc:
        return _backend_failure(exc, user_id, ctx, "initiate")

    result = verify_initiate_response(
        response, cloudmr_user_id=ctx.cloudmr_user_id, cloudapp_name=app_name,
        filename=filename, size=size,
    )
    if not app_state.session_manager.is_current(user_id, ctx.epoch):
        # The CloudMR account changed while CloudMR was answering.
        return _error("cloudmr_account_changed",
                      "Your CloudMR account changed during the upload. Please upload the file again.", 409)
    record = app_state.upload_store.create(
        user_id, ctx.identity, cloudapp_name=app_name, filename=filename, size=size, md5=md5,
        result=result,
    )
    logger.info("cloudmr upload initiated: user=%s... upload=%s... size=%d parts=%d app=%r",
                user_id[:8], record.handle[:6], size, record.part_count, app_name)
    return JSONResponse(
        {"uploadId": record.handle, "name": filename, "size": size, "partSize": PART_SIZE,
         "partUrls": list(result.part_urls)},
        status_code=201,
    )


@app.post(f"{PREFIX}/{{handle}}/complete")
@_route
async def complete_upload(handle: str, request: Request):
    """Finalize with the stored S3 key and upload ID, then confirm ownership."""
    user_id = await _open_webui_user(request)
    _require_enabled()
    body = await _json_object(request)
    ctx = await _cloudmr_context(user_id)
    store = app_state.upload_store
    record = store.get(handle, user_id, ctx.identity)
    client = app_state.upload_client

    if record.state == FINALIZED:
        return {"upload": record.public()}
    if record.state in (FAILED, CANCELLED):
        return _error("invalid_state", f"This upload was {record.state}. Please upload the file again.", 409)

    if record.state == INITIATED:
        parts = normalize_parts(body.get("parts"), record.part_count)
        try:
            response = await client.upload_finalize(
                ctx.token, upload_id=record.upload_id, key=record.key, parts=parts)
        except BrainAPIError as exc:
            if exc.status_code != 401:
                store.set_state(record, FAILED, expected=(INITIATED,))
            return _backend_failure(exc, user_id, ctx, "finalize")
        location = response.get("location")
        if not isinstance(location, str) or record.key.rsplit("/", 1)[-1].split("_", 1)[0] not in location:
            store.set_state(record, FAILED, expected=(INITIATED,))
            return _error("cloudmr_bad_response",
                          "CloudMR did not confirm the upload. Please upload the file again.", 502)
        store.set_state(record, COMPLETED, expected=(INITIATED,))

    # COMPLETED: the S3 object exists; confirm the data record is this user's.
    try:
        listing = await client.list_data(ctx.token, record.cloudapp_name)
    except BrainAPIError as exc:
        return _backend_failure(exc, user_id, ctx, "verify")    # retry re-verifies only
    if not verify_listed(listing, data_id=record.data_id, cloudmr_user_id=ctx.cloudmr_user_id,
                         key=record.key):
        store.set_state(record, FAILED, expected=(COMPLETED,))
        logger.warning("cloudmr upload ownership check failed: user=%s... upload=%s...",
                       user_id[:8], record.handle[:6])
        return _error("ownership_mismatch",
                      "CloudMR does not list this file under your account. Nothing was attached.", 502)
    store.set_state(record, FINALIZED, expected=(COMPLETED,))
    logger.info("cloudmr upload finalized: user=%s... upload=%s... file=%s",
                user_id[:8], record.handle[:6], record.data_id)
    return {"upload": record.public()}


@app.delete(f"{PREFIX}/{{handle}}")
@_route
async def cancel_upload(handle: str, request: Request):
    """Stop using an unfinished upload. Nothing in CloudMR is deleted."""
    user_id = await _open_webui_user(request)
    record = app_state.upload_store.get_own(handle, user_id)
    if record.state in (INITIATED, COMPLETED):
        app_state.upload_store.set_state(record, CANCELLED, expected=(INITIATED, COMPLETED))
        logger.info("cloudmr upload cancelled: user=%s... upload=%s...", user_id[:8], record.handle[:6])
    return {"upload": record.public()}


@app.post(f"{PREFIX}/attachments")
@_route
async def attach_uploads(request: Request):
    """Bind finalized uploads to the user message about to be sent."""
    user_id = await _open_webui_user(request)
    _require_enabled()
    body = await _json_object(request)
    ctx = await _cloudmr_context(user_id)
    records = app_state.upload_store.attach(
        user_id, ctx.identity, body.get("messageId"), body.get("uploadIds"))
    logger.info("cloudmr uploads attached: user=%s... files=%d", user_id[:8], len(records))
    return {"attached": [r.public() for r in records]}
