"""Verify which Open WebUI user a *browser* belongs to.

The account-linking page runs on 127.0.0.1:8001. Browsers send cookies by
host, not port, so a browser signed in to Open WebUI at 127.0.0.1:3000 also
sends Open WebUI's HttpOnly `token` session cookie to the linking page.

The adapter does not hold Open WebUI's signing secret. Instead it asks Open
WebUI itself, over the private Docker network, whose session that cookie is:
GET /api/v1/auths/ . In the running Open WebUI build that endpoint uses
`get_human_user`, which accepts only interactive browser sessions
(auth_type 'jwt' with typ 'session'), and `is_valid_token` checks revocation
(session stamp and session record). API keys and automation/sub-agent tokens
are rejected.

The cookie is sent as a Cookie header (not Authorization) so Open WebUI does
not echo the token back in its response. It is never logged.
"""

import re

import httpx


SESSION_COOKIE = "token"
_JWT_RE = re.compile(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")
_MAX_COOKIE_LENGTH = 4096


class IdentityUnavailable(Exception):
    """Open WebUI could not be asked. Fail closed."""


class WebUIIdentityVerifier:
    def __init__(self, base_url: str, transport: httpx.AsyncBaseTransport | None = None):
        if not base_url.startswith(("http://", "https://")):
            raise ValueError("Invalid Open WebUI URL")
        self._url = base_url.rstrip("/") + "/api/v1/auths/"
        self._transport = transport

    async def user_id_for_session(self, cookie_value: str | None) -> str | None:
        """Return the Open WebUI user ID of a browser session cookie, or None."""
        if (
            not isinstance(cookie_value, str)
            or len(cookie_value) > _MAX_COOKIE_LENGTH
            or not _JWT_RE.fullmatch(cookie_value)   # also blocks header injection
        ):
            return None

        try:
            async with httpx.AsyncClient(
                transport=self._transport, timeout=5.0, follow_redirects=False
            ) as client:
                response = await client.get(
                    self._url, headers={"Cookie": f"{SESSION_COOKIE}={cookie_value}"}
                )
        except httpx.HTTPError:
            raise IdentityUnavailable("open_webui_unreachable") from None

        if response.status_code in (401, 403):
            return None
        if response.status_code != 200:
            raise IdentityUnavailable(f"open_webui_http_{response.status_code}")
        try:
            user_id = response.json().get("id")
        except (ValueError, AttributeError):
            raise IdentityUnavailable("open_webui_bad_response") from None
        if not isinstance(user_id, str) or not user_id.strip() or len(user_id) > 128:
            return None
        return user_id
