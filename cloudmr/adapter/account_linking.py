"""CloudMR account linking: link codes, linking-page sessions, sign-in/refresh.

Identity rules
  * The Open WebUI user ID always comes from a verified source: the signed
    identity JWT (chat API) or Open WebUI's own validation of the browser's
    session cookie (linking page). Never from a URL or form field.
  * The CloudMR account ID and token expiry always come from a verified
    Cognito ID token. Never from the browser or the login response body.
  * Passwords are used for one upstream call and never stored or logged.
"""

import hashlib
import hmac
import logging
import os
import re
import secrets
import time
from dataclasses import dataclass, field
from threading import RLock
from typing import Callable

import jwt

from brain_client import BrainAPIError, BrainClient
from cognito_auth import (
    CLOUDMR_USER_ID_CLAIM,
    CognitoConfigError,
    CognitoIdTokenVerifier,
    TokenVerificationError,
    VerificationUnavailable,
)
from session_manager import SessionManager, StaleCredentialsError


logger = logging.getLogger("uvicorn.error")

LINK_CODE_TTL_SECONDS = 10 * 60
LINK_CODES_PER_USER = 5
LINK_CODES_TOTAL = 10_000

PAGE_SESSION_TTL_SECONDS = 15 * 60
PAGE_SESSIONS_TOTAL = 10_000
MAX_LOGIN_ATTEMPTS = 5

_CODE_RE = re.compile(r"[A-Za-z0-9_-]{43}")   # secrets.token_urlsafe(32)


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def fingerprint(value: str) -> str:
    """Short, non-reversible label for an identifier in logs (never a token)."""
    return "#" + _digest(value)[:10]


def _flag(name: str) -> bool:
    return os.getenv(name, "false").lower() == "true"


# --------------------------------------------------------------------- config

@dataclass(frozen=True)
class CloudMRAuthConfig:
    """Live CloudMR sign-in configuration. Incomplete => linking disabled.

    Sign-in, token refresh and Brain agent calls are three separate switches,
    all off by default. Enabling sign-in enables neither of the others.
    """
    live_enabled: bool = False
    api_base_url: str | None = None
    region: str | None = None
    user_pool_id: str | None = None
    app_client_id: str | None = None
    # Off: refresh tokens are discarded at sign-in and the user signs in again
    # when the ID token expires (refresh stays off until a backend issue,
    # reported to the CloudMR team, is fixed).
    refresh_enabled: bool = False
    # Chat calls to /api/agent/chat (off by default; needs sign-in): see app_state.
    brain_calls_requested: bool = False
    # .dat uploads to CloudMR storage from chat (off by default; needs sign-in).
    uploads_requested: bool = False

    @classmethod
    def from_env(cls) -> "CloudMRAuthConfig":
        return cls(
            live_enabled=_flag("CLOUDMR_LIVE_AUTH_ENABLED"),
            api_base_url=os.getenv("CLOUDMR_API_BASE_URL") or None,
            region=os.getenv("COGNITO_REGION") or None,
            user_pool_id=os.getenv("COGNITO_USER_POOL_ID") or None,
            app_client_id=os.getenv("COGNITO_APP_CLIENT_ID") or None,
            refresh_enabled=_flag("CLOUDMR_TOKEN_REFRESH_ENABLED"),
            brain_calls_requested=_flag("CLOUDMR_BRAIN_CALLS_ENABLED"),
            uploads_requested=_flag("CLOUDMR_UPLOADS_ENABLED"),
        )

    @property
    def complete(self) -> bool:
        return self.live_enabled and all(
            (self.api_base_url, self.region, self.user_pool_id, self.app_client_id)
        )


# ------------------------------------------------------------------ link codes

@dataclass
class _CodeRecord:
    user_id: str
    expires_at: float
    created_at: float


class LinkCodeStore:
    """Short-lived, single-use codes bound to the Open WebUI user who asked.

    Only SHA-256 digests are stored. A code presented by the wrong user is
    destroyed, so a leaked link cannot be retried.
    """

    def __init__(self, clock: Callable[[], float] = time.time, ttl: float = LINK_CODE_TTL_SECONDS):
        self._clock = clock
        self._ttl = ttl
        self._codes: dict[str, _CodeRecord] = {}
        self._lock = RLock()

    def create(self, user_id: str) -> str:
        if not isinstance(user_id, str) or not user_id:
            raise ValueError("Missing user ID")
        code = secrets.token_urlsafe(32)
        now = self._clock()
        with self._lock:
            self._purge(now)
            mine = sorted(
                (k for k, r in self._codes.items() if r.user_id == user_id),
                key=lambda k: self._codes[k].created_at,
            )
            for k in mine[: max(0, len(mine) - LINK_CODES_PER_USER + 1)]:
                del self._codes[k]
            while len(self._codes) >= LINK_CODES_TOTAL:
                del self._codes[min(self._codes, key=lambda k: self._codes[k].created_at)]
            self._codes[_digest(code)] = _CodeRecord(user_id, now + self._ttl, now)
        return code

    def consume(self, code: str | None, user_id: str) -> bool:
        """Atomically burn `code`; True only if it was valid for `user_id`."""
        if not isinstance(code, str) or not _CODE_RE.fullmatch(code):
            return False
        with self._lock:
            record = self._codes.pop(_digest(code), None)
        if record is None or record.expires_at <= self._clock():
            return False
        return hmac.compare_digest(record.user_id.encode(), user_id.encode())

    def _purge(self, now: float) -> None:
        for k in [k for k, r in self._codes.items() if r.expires_at <= now]:
            del self._codes[k]

    def __len__(self) -> int:
        with self._lock:
            return len(self._codes)


# -------------------------------------------------------- linking-page sessions

@dataclass(repr=False)
class PageSession:
    user_id: str
    csrf_token: str = field(repr=False)
    expires_at: float
    attempts: int = 0
    # One-time form state carried across the redirect after a failed sign-in
    # (POST -> 303 -> GET /link): the message to show and the identifier to
    # prefill. Never the password.
    notice: str | None = field(default=None, repr=False)
    identifier: str = field(default="", repr=False)

    def take_form_state(self) -> tuple[str | None, str]:
        notice, identifier = self.notice, self.identifier
        self.notice, self.identifier = None, ""
        return notice, identifier

    def __repr__(self) -> str:
        return f"PageSession(user={self.user_id[:8]}..., csrf=<redacted>, attempts={self.attempts})"


class PageSessionStore:
    """Server-side state of one linking-page visit.

    Created only after the link code and the browser's Open WebUI identity
    have both been verified; the ID is always server-generated (no fixation).
    """

    def __init__(self, clock: Callable[[], float] = time.time, ttl: float = PAGE_SESSION_TTL_SECONDS):
        self._clock = clock
        self._ttl = ttl
        self._sessions: dict[str, PageSession] = {}
        self._lock = RLock()

    def create(self, user_id: str) -> tuple[str, PageSession]:
        sid = secrets.token_urlsafe(32)
        now = self._clock()
        session = PageSession(user_id, secrets.token_urlsafe(32), now + self._ttl)
        with self._lock:
            for k in [k for k, s in self._sessions.items() if s.expires_at <= now]:
                del self._sessions[k]
            while len(self._sessions) >= PAGE_SESSIONS_TOTAL:
                del self._sessions[min(self._sessions, key=lambda k: self._sessions[k].expires_at)]
            self._sessions[_digest(sid)] = session
        return sid, session

    def get(self, sid: str | None) -> PageSession | None:
        if not isinstance(sid, str) or not _CODE_RE.fullmatch(sid):
            return None
        with self._lock:
            key = _digest(sid)
            session = self._sessions.get(key)
            if session is None:
                return None
            if session.expires_at <= self._clock():
                del self._sessions[key]
                return None
            return session

    def record_failed_attempt(self, sid: str) -> bool:
        """Count a failed sign-in. Returns False (and ends the session) at the limit."""
        with self._lock:
            key = _digest(sid)
            session = self._sessions.get(key)
            if session is None:
                return False
            session.attempts += 1
            if session.attempts >= MAX_LOGIN_ATTEMPTS:
                del self._sessions[key]
                return False
            return True

    def delete(self, sid: str | None) -> None:
        if isinstance(sid, str):
            with self._lock:
                self._sessions.pop(_digest(sid), None)


# --------------------------------------------------------------------- errors

class LinkError(Exception):
    """User-presentable failure. `code` is safe to log; `message` to display."""

    def __init__(self, code: str, message: str):
        super().__init__(code)
        self.code = code
        self.message = message


MSG_INVALID_CREDENTIALS = "Incorrect email or password. Please try again."
MSG_CHALLENGE = (
    "CloudMR could not complete this sign-in. If your account requires a password "
    "change, multi-factor authentication or administrator approval, complete that "
    "on the CloudMR website first, then try again."
)
MSG_UNAVAILABLE = "CloudMR sign-in is temporarily unavailable. Try again later."
MSG_DISABLED = "CloudMR sign-in is not enabled in this deployment yet."
MSG_STALE = "Your CloudMR connection changed while signing in. Please try again."
MSG_ACCOUNT_INCOMPLETE = (
    "This CloudMR account has no CloudMR user ID, so it cannot be connected. "
    "Contact the CloudMR team."
)


# -------------------------------------------------------------------- service

class AccountLinkService:
    def __init__(
        self,
        sessions: SessionManager,
        brain: BrainClient | None,
        verifier: CognitoIdTokenVerifier | None,
        clock: Callable[[], float] = time.time,
        refresh_enabled: bool = False,
    ):
        self.sessions = sessions
        self._brain = brain
        self._verifier = verifier
        self._clock = clock
        self.refresh_enabled = refresh_enabled is True
        self.codes = LinkCodeStore(clock=clock)
        self.pages = PageSessionStore(clock=clock)

    @classmethod
    def from_config(cls, config: CloudMRAuthConfig, sessions: SessionManager) -> "AccountLinkService":
        """Build the live service, or a disabled one if configuration is incomplete."""
        if not config.complete:
            return cls(sessions, None, None)
        try:
            verifier = CognitoIdTokenVerifier(config.region, config.user_pool_id, config.app_client_id)
            # Sign-in only: this client can never call /api/agent/chat.
            brain = BrainClient(config.api_base_url, agent_calls_enabled=False)
        except (CognitoConfigError, ValueError) as exc:
            logger.error("CloudMR sign-in disabled: invalid configuration (%s)", type(exc).__name__)
            return cls(sessions, None, None)
        return cls(sessions, brain, verifier, refresh_enabled=config.refresh_enabled)

    @property
    def enabled(self) -> bool:
        return self._brain is not None and self._verifier is not None

    def status(self) -> str:
        """One safe line describing the sign-in configuration (no secrets)."""
        if not self.enabled:
            return "CloudMR sign-in: disabled"
        return (
            f"CloudMR sign-in: enabled api={self._brain.base_url} "
            f"issuer={self._verifier.issuer} audience={self._verifier.client_id} "
            f"token_use=id alg=RS256 refresh={'enabled' if self.refresh_enabled else 'disabled'}"
        )

    async def _verified(self, id_token: str) -> dict:
        try:
            return await self._verifier.verify(id_token)
        except TokenVerificationError as exc:
            logger.warning("CloudMR token rejected: %s", exc)
            if str(exc) in ("missing_cloudmr_user_id", "invalid_cloudmr_user_id"):
                raise LinkError("missing_cloudmr_user_id", MSG_ACCOUNT_INCOMPLETE) from None
            raise LinkError("token_rejected", MSG_UNAVAILABLE) from None
        except VerificationUnavailable as exc:
            logger.warning("CloudMR token verification unavailable: %s", exc)
            raise LinkError("verification_unavailable", MSG_UNAVAILABLE) from None

    async def link_with_password(self, user_id: str, identifier: str, password: str) -> None:
        """Sign in to CloudMR and link the verified account to `user_id`."""
        if not self.enabled:
            raise LinkError("disabled", MSG_DISABLED)

        epoch = self.sessions.current_epoch(user_id)
        try:
            tokens = await self._brain.login_tokens(identifier, password)
        except BrainAPIError as exc:
            # Status only (no identifier, password or body): 404 means the account
            # does not exist in THIS deployment's user pool, 401 a wrong password.
            # The page shows one message for both (no account enumeration).
            logger.info("CloudMR /api/auth/login rejected sign-in: user=%s... status=%s",
                        user_id[:8], exc.status_code if exc.status_code is not None else exc.code)
            if exc.status_code in (400, 401, 404):
                # 404 "User not found" is reported like a bad password
                # (no account enumeration through this page).
                raise LinkError("invalid_credentials", MSG_INVALID_CREDENTIALS) from None
            if exc.code in ("missing_id_token", "invalid_auth_response", "invalid_refresh_token") \
                    or exc.status_code == 500:
                # Brain's login Lambda returns 500 when Cognito answers with a
                # challenge (it reads AuthenticationResult unconditionally).
                raise LinkError("challenge_or_bad_response", MSG_CHALLENGE) from None
            raise LinkError("upstream_unavailable", MSG_UNAVAILABLE) from None
        uid = user_id[:8]
        logger.info("CloudMR sign-in accepted by /api/auth/login: user=%s...", uid)

        claims = await self._verified(tokens.id_token)
        logger.info(
            "Cognito ID token verified: user=%s... alg=RS256 kid=%s signature=ok issuer=ok "
            "audience=ok token_use=id",
            uid, jwt.get_unverified_header(tokens.id_token).get("kid"),
        )
        sub, cloudmr_user_id = claims["sub"], claims[CLOUDMR_USER_ID_CLAIM]
        logger.info(
            "CloudMR identity mapped: user=%s... cognito_sub=%s cloudmr_user_id=%s same_value=%s",
            uid, fingerprint(sub), fingerprint(cloudmr_user_id), sub == cloudmr_user_id,
        )
        try:
            self.sessions.set_token(
                user_id,
                tokens.id_token,
                float(claims["exp"]),
                sub,
                # Not retained unless refresh is enabled.
                refresh_token=tokens.refresh_token if self.refresh_enabled else None,
                expected_epoch=epoch,
                cloudmr_user_id=cloudmr_user_id,
            )
        except StaleCredentialsError:
            raise LinkError("stale", MSG_STALE) from None
        except ValueError:
            raise LinkError("token_expired", MSG_UNAVAILABLE) from None
        logger.info(
            "CloudMR account linked: user=%s... valid_for=%ds refresh_token=%s epoch=%d",
            uid, int(float(claims["exp"]) - self._clock()),
            "kept" if self.refresh_enabled and tokens.refresh_token else "discarded",
            self.sessions.current_epoch(user_id),
        )

    def can_refresh(self, user_id: str) -> bool:
        return (
            self.enabled
            and self.refresh_enabled
            and self.sessions.get_refresh_context(user_id) is not None
        )

    async def refresh(self, user_id: str) -> bool:
        """Renew an expired ID token with the stored refresh token.

        Returns True if the user is authenticated afterwards. A rejected
        refresh token unlinks the account; a token for a different CloudMR
        account than the one linked is refused and unlinks.
        """
        if not self.enabled or not self.refresh_enabled:
            return False
        context = self.sessions.get_refresh_context(user_id)
        if context is None:
            return False
        try:
            tokens = await self._brain.refresh_tokens(context.refresh_token)
        except BrainAPIError as exc:
            if exc.status_code in (400, 401, 404):
                self._logout_if_current(user_id, context.epoch)
            logger.info("CloudMR token refresh failed: user=%s... reason=%s", user_id[:8], exc.code)
            return False

        try:
            claims = await self._verified(tokens.id_token)
        except LinkError:
            return False

        if not (
            hmac.compare_digest(claims["sub"].encode(), context.account_id.encode())
            and hmac.compare_digest(
                claims[CLOUDMR_USER_ID_CLAIM].encode(), context.cloudmr_user_id.encode()
            )
        ):
            logger.warning("CloudMR refresh returned a different account: user=%s...", user_id[:8])
            self._logout_if_current(user_id, context.epoch)
            return False

        try:
            self.sessions.set_token(
                user_id,
                tokens.id_token,
                float(claims["exp"]),
                claims["sub"],
                refresh_token=tokens.refresh_token or context.refresh_token,
                expected_epoch=context.epoch,
                cloudmr_user_id=claims[CLOUDMR_USER_ID_CLAIM],
            )
        except (StaleCredentialsError, ValueError):
            return self.sessions.is_authenticated(user_id)
        return True

    def _logout_if_current(self, user_id: str, epoch: int) -> None:
        try:
            self.sessions.logout(user_id, expected_epoch=epoch)
        except StaleCredentialsError:
            pass

    def unlink(self, user_id: str) -> None:
        self.sessions.logout(user_id)
        logger.info("CloudMR account unlinked: user=%s...", user_id[:8])
