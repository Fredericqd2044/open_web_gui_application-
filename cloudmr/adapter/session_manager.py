"""In-memory CloudMR token and session store.

Local-prototype limitations (by design, see docs/sessions-and-task-filtering.md):
  * All state is lost when the process or container restarts: users must
    re-link their CloudMR account. CloudMR session IDs are derived from
    (user, account, chat), so a chat keeps its CloudMR session (and the
    agent's conversation memory) after a restart.
  * State is per process: run the adapter as ONE process (server.py).
    Multiple workers or replicas would each hold different tokens/sessions.
  * Tokens are held in plain process memory (never logged or persisted).
"""

import json
import math
import time
from dataclasses import dataclass, field
from threading import RLock
from typing import Callable
from uuid import UUID, uuid5


# A token that expires within this many seconds is treated as already expired,
# so a CloudMR call never starts with a token that dies mid-request.
TOKEN_EXPIRY_MARGIN_SECONDS = 30

# Cognito's default refresh-token lifetime. The real pool value is unknown
# (template.yaml does not set RefreshTokenValidity), so never keep a refresh
# token longer than this after linking.
REFRESH_TOKEN_MAX_AGE_SECONDS = 30 * 24 * 60 * 60

# Bounds on session growth.
SESSION_IDLE_TTL_SECONDS = 24 * 60 * 60
MAX_SESSIONS_PER_USER = 100
MAX_TOTAL_SESSIONS = 10_000

# Opportunistic cleanup interval.
CLEANUP_INTERVAL_SECONDS = 60


class StaleCredentialsError(Exception):
    """The user's credentials changed (link, switch, logout) since the caller
    took its snapshot; the caller's update was discarded."""


@dataclass(repr=False)
class UserToken:
    token: str = field(repr=False)
    expires_at: float
    account_id: str                 # verified Cognito `sub`
    refresh_token: str | None = field(default=None, repr=False)
    linked_at: float = 0.0
    cloudmr_user_id: str = ""       # verified `custom:userId` (resource owner)

    @property
    def identity(self) -> tuple[str, str]:
        return (self.account_id, self.cloudmr_user_id)

    def __repr__(self) -> str:  # never expose tokens
        return (
            f"UserToken(account_id=<set>, expires_at={self.expires_at:.0f}, "
            f"token=<redacted>, refresh_token="
            f"{'<redacted>' if self.refresh_token else None})"
        )


@dataclass(frozen=True, repr=False)
class SessionContext:
    """Atomic snapshot used for one CloudMR call."""
    session_id: str
    token: str = field(repr=False)
    account_id: str
    cloudmr_user_id: str
    epoch: int

    def __repr__(self) -> str:
        return f"SessionContext(session_id={self.session_id[:8]}..., token=<redacted>, epoch={self.epoch})"


@dataclass(frozen=True, repr=False)
class RefreshContext:
    refresh_token: str = field(repr=False)
    account_id: str
    cloudmr_user_id: str
    epoch: int

    def __repr__(self) -> str:
        return f"RefreshContext(refresh_token=<redacted>, epoch={self.epoch})"


@dataclass(frozen=True, repr=False)
class UserContext:
    """Atomic snapshot of a user's CloudMR credentials, not tied to a chat
    (used for file uploads, which belong to the account, not a conversation)."""
    token: str = field(repr=False)
    account_id: str
    cloudmr_user_id: str
    epoch: int

    @property
    def identity(self) -> tuple[str, str]:
        return (self.account_id, self.cloudmr_user_id)

    def __repr__(self) -> str:
        return f"UserContext(token=<redacted>, epoch={self.epoch})"


@dataclass
class _SessionRecord:
    session_id: str
    last_used: float


# (open_webui_user_id, cognito_sub, cloudmr_user_id, chat_id)
_SessionKey = tuple[str, str, str, str]


# Namespace for CloudMR session IDs (a fixed, public constant; not a secret).
SESSION_ID_NAMESPACE = UUID("6f1d3c2a-7b4e-5d8f-9a0b-1c2d3e4f5a6b")


def stable_session_id(user_id: str, account_id: str, cloudmr_user_id: str, chat_id: str) -> str:
    """The CloudMR sessionId of one (Open WebUI user, CloudMR account, chat).

    Deterministic, so the same chat keeps the same CloudMR session across
    adapter restarts and idle cleanup: CloudMR Brain keeps the conversation in
    AgentCore memory under this ID (namespaced by the CloudMR user ID on the
    backend), and a new ID would start an empty conversation. Any change of
    user, account or chat gives a different ID, as before.
    """
    return str(uuid5(SESSION_ID_NAMESPACE, json.dumps([user_id, account_id, cloudmr_user_id, chat_id])))


def _require_str(name: str, value) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Missing or invalid {name}")
    return value


class SessionManager:
    def __init__(
        self,
        clock: Callable[[], float] = time.time,
        expiry_margin: float = TOKEN_EXPIRY_MARGIN_SECONDS,
        session_idle_ttl: float = SESSION_IDLE_TTL_SECONDS,
        max_sessions_per_user: int = MAX_SESSIONS_PER_USER,
        max_total_sessions: int = MAX_TOTAL_SESSIONS,
        refresh_max_age: float = REFRESH_TOKEN_MAX_AGE_SECONDS,
    ):
        self._clock = clock
        self._margin = expiry_margin
        self._idle_ttl = session_idle_ttl
        self._max_per_user = max_sessions_per_user
        self._max_total = max_total_sessions
        self._refresh_max_age = refresh_max_age

        self._tokens: dict[str, UserToken] = {}
        self._sessions: dict[_SessionKey, _SessionRecord] = {}
        # Incremented on every credential change (link, refresh, switch,
        # logout). Lets slow async operations detect that they are stale.
        self._epochs: dict[str, int] = {}
        self._lock = RLock()
        self._last_cleanup = clock()

    def __repr__(self) -> str:
        with self._lock:
            return (
                f"SessionManager(users_with_tokens={len(self._tokens)}, "
                f"sessions={len(self._sessions)})"
            )

    # ------------------------------------------------------------------ epochs

    def current_epoch(self, user_id: str) -> int:
        with self._lock:
            return self._epochs.get(user_id, 0)

    def _bump(self, user_id: str) -> None:
        self._epochs[user_id] = self._epochs.get(user_id, 0) + 1

    def _check_epoch(self, user_id: str, expected_epoch: int | None) -> None:
        if expected_epoch is not None and self._epochs.get(user_id, 0) != expected_epoch:
            raise StaleCredentialsError("Credentials changed concurrently")

    # ------------------------------------------------------------------ tokens

    def set_token(
        self,
        user_id: str,
        token: str,
        expires_at: float,
        account_id: str,
        refresh_token: str | None = None,
        expected_epoch: int | None = None,
        *,
        cloudmr_user_id: str,
    ) -> None:
        """Link (or refresh) a CloudMR token for an Open WebUI user.

        `account_id` is the verified Cognito `sub` and `cloudmr_user_id` the
        verified `custom:userId` (CloudMR's resource-owner ID) of the token.
        The CloudMR account is the pair of both. Linking a *different*
        account drops every session of the previous account, so
        sessions can never cross accounts. With `expected_epoch`, the update
        is applied only if nothing changed the user's credentials since the
        caller read the epoch (prevents stale credentials being restored
        after a concurrent logout or account switch).
        """
        _require_str("user ID", user_id)
        _require_str("token", token)
        _require_str("account ID", account_id)
        _require_str("CloudMR user ID", cloudmr_user_id)
        if refresh_token is not None:
            _require_str("refresh token", refresh_token)

        if (
            isinstance(expires_at, bool)
            or not isinstance(expires_at, (int, float))
            or not math.isfinite(expires_at)
        ):
            raise ValueError("Invalid token expiry")

        now = self._clock()
        if expires_at <= now + self._margin:
            raise ValueError("Token already expired or about to expire")

        with self._lock:
            self._check_epoch(user_id, expected_epoch)

            identity = (account_id, cloudmr_user_id)
            previous = self._tokens.get(user_id)
            same_account = previous is not None and previous.identity == identity

            # Account switch: drop every session of any *other* account,
            # whether or not the previous token is still valid. A refresh of
            # the same account keeps the user's existing sessions.
            self._drop_sessions(user_id, keep_identity=identity)

            self._tokens[user_id] = UserToken(
                token=token,
                expires_at=float(expires_at),
                account_id=account_id,
                refresh_token=refresh_token,
                linked_at=previous.linked_at if same_account else now,
                cloudmr_user_id=cloudmr_user_id,
            )
            self._bump(user_id)

    def _valid_record(self, user_id: str) -> UserToken | None:
        record = self._tokens.get(user_id)
        if record is None or record.expires_at <= self._clock() + self._margin:
            return None
        return record

    def get_token(self, user_id: str) -> str | None:
        with self._lock:
            record = self._valid_record(user_id)
            return record.token if record else None

    def get_account_id(self, user_id: str) -> str | None:
        with self._lock:
            record = self._valid_record(user_id)
            return record.account_id if record else None

    def get_cloudmr_user_id(self, user_id: str) -> str | None:
        with self._lock:
            record = self._valid_record(user_id)
            return record.cloudmr_user_id if record else None

    def is_authenticated(self, user_id: str) -> bool:
        return self.get_token(user_id) is not None

    def get_user_context(self, user_id: str) -> UserContext:
        """Token, CloudMR identity and epoch from one locked snapshot.

        Raises PermissionError when the user has no valid CloudMR token.
        """
        _require_str("user ID", user_id)
        with self._lock:
            record = self._valid_record(user_id)
            if record is None:
                raise PermissionError("User is not authenticated with CloudMR")
            return UserContext(
                token=record.token,
                account_id=record.account_id,
                cloudmr_user_id=record.cloudmr_user_id,
                epoch=self._epochs.get(user_id, 0),
            )

    def get_refresh_context(self, user_id: str) -> RefreshContext | None:
        """A refresh token usable now, or None."""
        with self._lock:
            record = self._tokens.get(user_id)
            if (
                record is None
                or not record.refresh_token
                or self._clock() - record.linked_at > self._refresh_max_age
            ):
                return None
            return RefreshContext(
                refresh_token=record.refresh_token,
                account_id=record.account_id,
                cloudmr_user_id=record.cloudmr_user_id,
                epoch=self._epochs.get(user_id, 0),
            )

    # ---------------------------------------------------------------- sessions

    def get_session_context(self, user_id: str, chat_id: str) -> SessionContext:
        """Atomically validate the token and get/create the chat's session.

        Token, account and session come from one locked snapshot, so a
        concurrent account switch can never pair a token with another
        account's session.
        """
        _require_str("user ID", user_id)
        _require_str("chat ID", chat_id)

        with self._lock:
            self._maybe_cleanup()

            record = self._valid_record(user_id)
            if record is None:
                raise PermissionError("User is not authenticated with CloudMR")

            now = self._clock()
            key = (user_id, record.account_id, record.cloudmr_user_id, chat_id)
            session = self._sessions.get(key)

            if session is not None and now - session.last_used > self._idle_ttl:
                del self._sessions[key]
                session = None

            if session is None:
                self._enforce_limits(user_id)
                session = _SessionRecord(
                    session_id=stable_session_id(*key), last_used=now)
                self._sessions[key] = session
            else:
                session.last_used = now

            return SessionContext(
                session_id=session.session_id,
                token=record.token,
                account_id=record.account_id,
                cloudmr_user_id=record.cloudmr_user_id,
                epoch=self._epochs.get(user_id, 0),
            )

    def get_or_create_session(self, user_id: str, chat_id: str) -> str:
        return self.get_session_context(user_id, chat_id).session_id

    def is_current(self, user_id: str, epoch: int) -> bool:
        """True if no credential change happened since `epoch` was read."""
        with self._lock:
            return self._epochs.get(user_id, 0) == epoch

    def _enforce_limits(self, user_id: str) -> None:
        """Make room for one new session for `user_id` (LRU eviction)."""
        user_keys = [k for k in self._sessions if k[0] == user_id]
        while len(user_keys) >= self._max_per_user:
            oldest = min(user_keys, key=lambda k: self._sessions[k].last_used)
            del self._sessions[oldest]
            user_keys.remove(oldest)

        while len(self._sessions) >= self._max_total:
            oldest = min(self._sessions, key=lambda k: self._sessions[k].last_used)
            del self._sessions[oldest]

    def _drop_sessions(self, user_id: str, keep_identity: tuple[str, str] | None = None) -> None:
        for key in [k for k in self._sessions if k[0] == user_id]:
            if keep_identity is None or (key[1], key[2]) != keep_identity:
                del self._sessions[key]

    def session_count(self, user_id: str | None = None) -> int:
        with self._lock:
            if user_id is None:
                return len(self._sessions)
            return sum(1 for k in self._sessions if k[0] == user_id)

    # ----------------------------------------------------------------- cleanup

    def logout(self, user_id: str, expected_epoch: int | None = None) -> None:
        """Unlink the CloudMR account and forget all of the user's sessions."""
        with self._lock:
            self._check_epoch(user_id, expected_epoch)
            self._tokens.pop(user_id, None)
            self._drop_sessions(user_id)
            self._bump(user_id)

    # Backwards-compatible name.
    clear_user = logout

    def cleanup_expired(self) -> tuple[int, int]:
        """Remove dead tokens and idle sessions. Returns (tokens, sessions) removed.

        A token record is dead when its ID token has expired and it has no
        refresh token still within its maximum age.
        """
        with self._lock:
            now = self._clock()
            self._last_cleanup = now

            dead_users = [
                uid for uid, rec in self._tokens.items()
                if rec.expires_at <= now
                and (not rec.refresh_token or now - rec.linked_at > self._refresh_max_age)
            ]
            for uid in dead_users:
                del self._tokens[uid]
                self._bump(uid)

            idle = [
                k for k, s in self._sessions.items()
                if now - s.last_used > self._idle_ttl
            ]
            for k in idle:
                del self._sessions[k]

            return len(dead_users), len(idle)

    # Backwards-compatible name.
    def cleanup_expired_tokens(self) -> None:
        self.cleanup_expired()

    def _maybe_cleanup(self) -> None:
        if self._clock() - self._last_cleanup >= CLEANUP_INTERVAL_SECONDS:
            self.cleanup_expired()
