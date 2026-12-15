"""Browser-facing CloudMR account-linking page (published on localhost only;
127.0.0.1:8001 for the original deployment, see app_state).

Flow
  1. The chat reply for an unlinked user contains
     {LINK_PUBLIC_ORIGIN}/link/start?code=<single-use code bound to that user>.
  2. GET /link/start: Open WebUI confirms whose browser session this is; the
     code is burned and must belong to that same user. A fresh, server-side
     page session (SameSite=Strict cookie + CSRF token) is created and the
     browser is redirected to /link, removing the code from the address bar.
  3. GET /link shows the form. POST /link/login and POST /link/unlink require
     the page session, its CSRF token, an exact Origin match, and the browser's
     Open WebUI identity re-verified as the same user.

Passwords are posted only to this page (never through chat) and used for one
upstream sign-in call. No access log is written here because URLs carry codes.
"""

import hmac
import html
import logging
from urllib.parse import parse_qs

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

import app_state
from account_linking import LinkError, MAX_LOGIN_ATTEMPTS, MSG_DISABLED
from webui_identity import SESSION_COOKIE, IdentityUnavailable


logger = logging.getLogger("uvicorn.error")

PAGE_COOKIE = "cloudmr_link_sid"
MAX_FORM_BYTES = 4096
MAX_IDENTIFIER_LENGTH = 254
MAX_PASSWORD_LENGTH = 256

SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; "
        "frame-ancestors 'none'; base-uri 'none'"
    ),
    "Cache-Control": "no-store",
    "Pragma": "no-cache",
    # Not "no-referrer": under that policy browsers send `Origin: null` on this
    # page's own form POSTs, so the exact Origin check below could never pass.
    # "same-origin" sends nothing to other sites (the address bar never holds
    # the link code: /link/start redirects at once) and keeps Origin intact.
    "Referrer-Policy": "same-origin",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
}

app = FastAPI(title="CloudMR account linking", docs_url=None, redoc_url=None, openapi_url=None)


@app.middleware("http")
async def guard(request: Request, call_next):
    # DNS-rebinding protection: only the configured public host is served.
    expected_host = app_state.LINK_PUBLIC_ORIGIN.split("://", 1)[1]
    if request.headers.get("host") != expected_host:
        response = Response("Invalid host", status_code=400)
    else:
        response = await call_next(request)
    for name, value in SECURITY_HEADERS.items():
        response.headers[name] = value
    return response


# ---------------------------------------------------------------- rendering

_STYLE = """
body{font-family:system-ui,sans-serif;max-width:32rem;margin:3rem auto;padding:0 1rem;color:#222}
h1{font-size:1.3rem} .box{border:1px solid #ddd;border-radius:8px;padding:1rem 1.25rem;margin:1rem 0}
label{display:block;margin:.6rem 0 .2rem} input[type=text],input[type=password]{width:100%;padding:.5rem;box-sizing:border-box}
button{margin-top:1rem;padding:.5rem 1rem} .err{color:#a40000} .muted{color:#666;font-size:.9rem}
"""


def _page(title: str, body: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse(
        f"<!DOCTYPE html><html lang=en><head><meta charset=utf-8>"
        f"<meta name=viewport content='width=device-width,initial-scale=1'>"
        f"<title>{html.escape(title)}</title><style>{_STYLE}</style></head>"
        f"<body><h1>{html.escape(title)}</h1>{body}</body></html>",
        status_code=status,
    )


def _message(title: str, text: str, status: int) -> HTMLResponse:
    return _page(title, f"<div class=box><p>{html.escape(text)}</p></div>", status)


MSG_NEW_LINK = "Send a new message to cloudmr-brain in Open WebUI to get a new link."


def _no_identity() -> HTMLResponse:
    return _message(
        "Sign in to Open WebUI first",
        f"This browser is not signed in to Open WebUI at {app_state.OPEN_WEBUI_PUBLIC_URL}. Sign in "
        "there in this same browser first. " + MSG_NEW_LINK,
        401,
    )


def _identity_unavailable() -> HTMLResponse:
    return _message("Temporarily unavailable",
                    "Your Open WebUI sign-in could not be checked right now. Try again shortly.", 503)


def _expired() -> HTMLResponse:
    return _message("Link expired", "This page has expired or was already used. " + MSG_NEW_LINK, 400)


def _form_page(session, user_id: str, error: str | None = None, identifier: str = "") -> HTMLResponse:
    csrf = html.escape(session.csrf_token)
    linked = app_state.session_manager.is_authenticated(user_id)
    status = (
        "A CloudMR account is connected to your Open WebUI account."
        if linked else "No CloudMR account is connected to your Open WebUI account."
    )
    parts = [f"<div class=box><p>{html.escape(status)}</p></div>"]
    if error:
        parts.append(f"<p class=err role=alert>{html.escape(error)}</p>")
    if session.attempts:
        left = MAX_LOGIN_ATTEMPTS - session.attempts
        parts.append(f"<p class=muted>{left} sign-in attempt{'s' if left != 1 else ''} left on this page.</p>")

    if app_state.link_service.enabled:
        parts.append(
            "<form class=box method=post action=/link/login autocomplete=on>"
            f"<input type=hidden name=csrf value='{csrf}'>"
            f"<p>{'Connect a different' if linked else 'Connect your'} CloudMR account:</p>"
            "<label for=email>CloudMR email or username</label>"
            f"<input id=email name=email type=text autocomplete=username maxlength={MAX_IDENTIFIER_LENGTH} "
            f"value=\"{html.escape(identifier, quote=True)}\" required{' autofocus' if not identifier else ''}>"
            "<label for=password>CloudMR password</label>"
            f"<input id=password name=password type=password autocomplete=current-password maxlength={MAX_PASSWORD_LENGTH} "
            f"required{' autofocus' if identifier else ''}>"
            "<button type=submit>Connect CloudMR account</button>"
            "<p class=muted>Your password is sent only to CloudMR to sign you in. It is never stored, "
            "and it must never be typed into the chat.</p></form>"
        )
    else:
        parts.append(f"<div class=box><p>{html.escape(MSG_DISABLED)}</p></div>")

    if linked:
        parts.append(
            "<form class=box method=post action=/link/unlink>"
            f"<input type=hidden name=csrf value='{csrf}'>"
            "<p>Disconnect CloudMR from your Open WebUI account (signs CloudMR out here):</p>"
            "<button type=submit>Disconnect CloudMR account</button></form>"
        )
    return _page("CloudMR account", "".join(parts))


def _clear_cookie(response: Response) -> Response:
    response.delete_cookie(PAGE_COOKIE, path="/link")
    return response


# ---------------------------------------------------------------- identity

async def _browser_user(request: Request) -> str | None:
    """Open WebUI user of this browser; raises IdentityUnavailable."""
    return await app_state.webui_identity.user_id_for_session(request.cookies.get(SESSION_COOKIE))


async def _page_context(request: Request):
    """(sid, session, user_id) for a valid page session of the current browser user,
    or an HTMLResponse describing why not."""
    sid = request.cookies.get(PAGE_COOKIE)
    session = app_state.link_service.pages.get(sid)
    if session is None:
        return _clear_cookie(_expired())
    try:
        user_id = await _browser_user(request)
    except IdentityUnavailable:
        return _identity_unavailable()
    if user_id is None or not hmac.compare_digest(user_id.encode(), session.user_id.encode()):
        # Open WebUI user signed out or changed since the link was opened.
        app_state.link_service.pages.delete(sid)
        logger.warning("link page: browser identity changed, session ended")
        return _clear_cookie(_no_identity() if user_id is None else _expired())
    return sid, session, user_id


async def _post_context(request: Request):
    """Validate a state-changing POST. Returns (sid, session, user_id, form) or a response."""
    if request.headers.get("origin") != app_state.LINK_PUBLIC_ORIGIN:
        logger.warning("link page: POST rejected, bad origin")
        return _message("Request blocked", "This request did not come from the CloudMR linking page.", 403)
    if request.headers.get("sec-fetch-site", "same-origin") != "same-origin":
        return _message("Request blocked", "This request did not come from the CloudMR linking page.", 403)
    if request.headers.get("content-type", "").split(";")[0].strip() != "application/x-www-form-urlencoded":
        return _message("Bad request", "Unsupported form encoding.", 415)

    body = await request.body()
    if len(body) > MAX_FORM_BYTES:
        return _message("Bad request", "Form too large.", 413)
    try:
        raw = parse_qs(body.decode("utf-8"), keep_blank_values=True, strict_parsing=bool(body),
                       max_num_fields=10)
    except (UnicodeDecodeError, ValueError):
        return _message("Bad request", "Malformed form.", 400)
    if any(len(v) != 1 for v in raw.values()):
        return _message("Bad request", "Malformed form.", 400)
    form = {k: v[0] for k, v in raw.items()}

    context = await _page_context(request)
    if isinstance(context, Response):
        return context
    sid, session, user_id = context

    if not hmac.compare_digest(form.get("csrf", "").encode(), session.csrf_token.encode()):
        logger.warning("link page: POST rejected, CSRF token mismatch")
        app_state.link_service.pages.delete(sid)
        return _clear_cookie(_message("Request blocked", "Security check failed. " + MSG_NEW_LINK, 403))
    return sid, session, user_id, form


def _back_to_form(session, notice: str, identifier: str) -> Response:
    """Return to the sign-in form after a failed POST (303 -> GET /link), keeping
    the page session, so reloading never resubmits the password."""
    session.notice, session.identifier = notice, identifier
    return RedirectResponse("/link", status_code=303)


# ------------------------------------------------------------------- routes

@app.get("/link/start")
async def link_start(request: Request, code: str | None = None):
    try:
        user_id = await _browser_user(request)
    except IdentityUnavailable:
        return _identity_unavailable()
    if user_id is None:
        logger.info("link start: no Open WebUI browser session")
        return _no_identity()

    if not app_state.link_service.codes.consume(code, user_id):
        # The chat link is single-use. If this browser still holds its own,
        # unexpired sign-in page for this same Open WebUI user (for example the
        # link was clicked again after a failed attempt), go back to that page
        # instead: no new page session, attempt count and expiry unchanged.
        existing = app_state.link_service.pages.get(request.cookies.get(PAGE_COOKIE))
        if existing is not None and hmac.compare_digest(existing.user_id.encode(), user_id.encode()):
            logger.info("link start: code already used, resuming this browser's sign-in page (user=%s...)",
                        user_id[:8])
            return RedirectResponse("/link", status_code=303)
        logger.warning("link start: invalid, expired, reused or foreign code (user=%s...)", user_id[:8])
        return _message("Link not valid",
                        "This link is invalid, expired, already used, or was created for a different "
                        "Open WebUI user. " + MSG_NEW_LINK, 400)

    old_sid = request.cookies.get(PAGE_COOKIE)
    app_state.link_service.pages.delete(old_sid)
    sid, _ = app_state.link_service.pages.create(user_id)

    response = RedirectResponse("/link", status_code=303)
    response.set_cookie(
        PAGE_COOKIE, sid, max_age=15 * 60, path="/link", httponly=True, samesite="strict",
        secure=app_state.LINK_PUBLIC_ORIGIN.startswith("https://"),
    )
    logger.info("link start: page session created (user=%s...)", user_id[:8])
    return response


@app.get("/link")
async def link_page(request: Request):
    context = await _page_context(request)
    if isinstance(context, Response):
        return context
    _, session, user_id = context
    error, identifier = session.take_form_state()
    return _form_page(session, user_id, error, identifier)


@app.post("/link/login")
async def link_login(request: Request):
    context = await _post_context(request)
    if isinstance(context, Response):
        return context
    sid, session, user_id, form = context
    service = app_state.link_service

    identifier = form.get("email", "").strip()
    password = form.get("password", "")
    if (
        not identifier or not password
        or len(identifier) > MAX_IDENTIFIER_LENGTH or len(password) > MAX_PASSWORD_LENGTH
    ):
        return _back_to_form(session, "Enter your CloudMR email or username and password.",
                             identifier[:MAX_IDENTIFIER_LENGTH])

    logger.info(
        "link login: Open WebUI browser identity re-verified, CSRF/Origin ok (user=%s...)",
        user_id[:8],
    )
    try:
        await service.link_with_password(user_id, identifier, password)
    except LinkError as exc:
        logger.info("link login failed: user=%s... reason=%s", user_id[:8], exc.code)
        if exc.code == "disabled":
            return _back_to_form(session, exc.message, identifier)
        if not service.pages.record_failed_attempt(sid):
            # Limit reached: the page session is gone; a new chat link is needed.
            return _clear_cookie(_message("Too many attempts", "Too many failed sign-in attempts. "
                                          + MSG_NEW_LINK, 429))
        return _back_to_form(session, exc.message, identifier)

    service.pages.delete(sid)
    return _clear_cookie(_message(
        "CloudMR account connected",
        "Your CloudMR account is now connected to your Open WebUI account. "
        "You can close this tab and send your message again in Open WebUI.",
        200,
    ))


@app.post("/link/unlink")
async def link_unlink(request: Request):
    context = await _post_context(request)
    if isinstance(context, Response):
        return context
    sid, _, user_id, _ = context
    app_state.link_service.unlink(user_id)
    app_state.link_service.pages.delete(sid)
    return _clear_cookie(_message(
        "CloudMR account disconnected",
        "Your CloudMR account was disconnected and signed out of this adapter.",
        200,
    ))
