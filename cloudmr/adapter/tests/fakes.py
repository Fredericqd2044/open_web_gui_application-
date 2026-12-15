"""Test doubles: a Cognito issuer with generated RSA keys, a CloudMR auth
backend shaped like the real Lambdas, and Open WebUI's session endpoint.
All are httpx.MockTransport based: no real network, no real credentials."""

import asyncio
import json
import time
import uuid
from functools import lru_cache

import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm

REGION = "us-east-1"
POOL_ID = "us-east-1_TestPool01"
CLIENT_ID = "testclientid0123456789abcd"
ISSUER = f"https://cognito-idp.{REGION}.amazonaws.com/{POOL_ID}"
JWKS_URL = f"{ISSUER}/.well-known/jwks.json"
BRAIN_URL = "https://mock-cloudmr.invalid/Prod"
WEBUI_URL = "http://cloudmr-webui:8080"


@lru_cache(maxsize=8)
def rsa_key(n: int):
    """Generated test signing keys (cached per test run)."""
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def public_jwk(kid: str, key) -> dict:
    jwk = RSAAlgorithm.to_jwk(key.public_key(), as_dict=True)
    return {**jwk, "kid": kid, "alg": "RS256", "use": "sig"}


class FakeCognito:
    def __init__(self):
        self.published = {"kid-1": rsa_key(1)}   # kid -> private key
        self.jwks_calls = 0
        self.jwks_mode = "ok"                    # ok | http_500 | network | malformed | huge | no_keys
        self.transport = httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        assert str(request.url) == JWKS_URL, f"unexpected JWKS URL {request.url}"
        self.jwks_calls += 1
        if self.jwks_mode == "network":
            raise httpx.ConnectError("down", request=request)
        if self.jwks_mode == "http_500":
            return httpx.Response(500)
        if self.jwks_mode == "malformed":
            return httpx.Response(200, content=b"not json")
        if self.jwks_mode == "huge":
            return httpx.Response(200, content=b"{" + b" " * 70_000 + b"}")
        if self.jwks_mode == "no_keys":
            return httpx.Response(200, json={"keys": []})
        return httpx.Response(200, json={"keys": [public_jwk(k, v) for k, v in self.published.items()]})

    def rotate(self, new_kid: str = "kid-2", drop_old: bool = True) -> None:
        if drop_old:
            self.published = {}
        self.published[new_kid] = rsa_key(2)

    def id_token(self, sub="__auto__", kid="kid-1", key=None, alg="RS256", extra_headers=None, **overrides):
        now = int(time.time())
        claims = {
            "sub": str(uuid.uuid4()) if sub == "__auto__" else sub,
            "iss": ISSUER,
            "aud": CLIENT_ID,
            "token_use": "id",
            "auth_time": now,
            "iat": now,
            "exp": now + 3600,
            "email": "researcher@example.invalid",
            "custom:userId": "cloudmr-user-1",
        }
        claims.update(overrides)
        claims = {k: v for k, v in claims.items() if v is not None}
        headers = {"kid": kid, **(extra_headers or {})}
        signing_key = key if key is not None else self.published.get(kid, rsa_key(1))
        return jwt.encode(claims, signing_key, algorithm=alg, headers=headers)


class FakeBrainAuth:
    """Mirrors functions/auth/login.py and refresh.py response shapes."""

    def __init__(self, cognito: FakeCognito):
        self.cognito = cognito
        # email -> (password, Cognito sub, custom:userId). As in the real pool,
        # the CloudMR user ID is a separate UUID, not the sub.
        self.accounts = {
            "alice@example.invalid": ("correct-horse-A1", "sub-alice-0001", "cmr-uid-alice-0001"),
            "bob@example.invalid": ("correct-horse-B2", "sub-bob-0002", "cmr-uid-bob-0002"),
        }
        # ok | challenge | malformed | not_json | http_502 | network | bad_token
        # | bad_issuer | no_cloudmr_id | bad_cloudmr_id | body_user_id_lies
        self.login_mode = "ok"
        # ok | rejected | network | other_sub | other_cloudmr_id | rotate | forged
        self.refresh_mode = "ok"
        self.refresh_tokens: dict[str, str] = {}
        self.login_calls = 0
        self.refresh_calls = 0
        self.gate: asyncio.Event | None = None   # hold responses to test races
        self.transport = httpx.MockTransport(self._handle)

    async def _handle(self, request: httpx.Request) -> httpx.Response:
        if self.gate is not None:
            await self.gate.wait()
        body = json.loads(request.content)
        path = request.url.path
        if path == "/Prod/api/auth/login":
            return self._login(request, body)
        if path == "/Prod/api/auth/refresh":
            return self._refresh(request, body)
        return httpx.Response(404)

    def _login(self, request, body):
        self.login_calls += 1
        mode = self.login_mode
        if mode == "network":
            raise httpx.ConnectError("down", request=request)
        if mode == "challenge":   # real Lambda: KeyError 'AuthenticationResult' -> 500
            return httpx.Response(500, json={"success": False,
                                             "message": "Error during login: 'AuthenticationResult'"})
        if mode == "http_502":
            return httpx.Response(502)
        if mode == "malformed":
            return httpx.Response(200, json={"success": True, "message": "Login successful"})
        if mode == "not_json":
            return httpx.Response(200, content=b"<html>")
        account = self.accounts.get(body.get("email"))
        if account is None:
            return httpx.Response(404, json={"success": False, "message": "User not found"})
        password, sub, cloudmr_id = account
        if body.get("password") != password:
            return httpx.Response(401, json={"success": False, "message": "Invalid username or password"})
        claims = {"custom:userId": cloudmr_id}
        if mode == "bad_token":
            claims["aud"] = "some-other-client"
        elif mode == "bad_issuer":
            claims["iss"] = "https://cognito-idp.us-east-1.amazonaws.com/us-east-1_OtherPool9"
        elif mode == "no_cloudmr_id":
            claims["custom:userId"] = None          # claim omitted
        elif mode == "bad_cloudmr_id":
            claims["custom:userId"] = "../../etc"
        id_token = self.cognito.id_token(sub=sub, **claims)
        refresh = f"mock-refresh-{uuid.uuid4().hex}"
        self.refresh_tokens[refresh] = (sub, cloudmr_id)
        # The adapter must ignore the response body's user_id.
        body_user_id = "cmr-uid-bob-0002" if mode == "body_user_id_lies" else cloudmr_id
        return httpx.Response(200, json={
            "success": True, "message": "Login successful",
            "id_token": id_token, "access_token": id_token, "refresh_token": refresh,
            "expires_in": 3600, "user_id": body_user_id,
            "auth_response": {"AuthenticationResult": {"AccessToken": "mock-access-token-not-used"}},
        })

    def _refresh(self, request, body):
        self.refresh_calls += 1
        if self.refresh_mode == "network":
            raise httpx.ConnectError("down", request=request)
        identity = self.refresh_tokens.get(body.get("refresh_token"))
        if identity is None or self.refresh_mode == "rejected":
            return httpx.Response(401, json={"success": False, "message": "Invalid or expired refresh token"})
        sub, cloudmr_id = identity
        if self.refresh_mode == "other_sub":
            sub = "sub-someone-else"
        if self.refresh_mode == "other_cloudmr_id":
            cloudmr_id = "cmr-uid-someone-else"
        forged_key = rsa_key(7) if self.refresh_mode == "forged" else None
        data = {"id_token": self.cognito.id_token(sub=sub, key=forged_key, **{"custom:userId": cloudmr_id}),
                "expires_in": 3600}
        data["access_token"] = data["id_token"]
        if self.refresh_mode == "rotate":
            new = f"mock-refresh-{uuid.uuid4().hex}"
            self.refresh_tokens[new] = (sub, cloudmr_id)
            data["refresh_token"] = new
        return httpx.Response(200, json=data)


def session_cookie(name: str) -> str:
    """A JWT-shaped stand-in for an Open WebUI session cookie."""
    return f"eyJhbGciOiJIUzI1NiJ9.{name}.c2lnbmF0dXJl"


class FakeWebUI:
    """Open WebUI GET /api/v1/auths/: cookie session -> user."""

    def __init__(self):
        self.sessions: dict[str, str] = {}   # cookie value -> user id
        self.mode = "ok"                     # ok | network | http_500
        self.calls = 0
        self.transport = httpx.MockTransport(self._handle)

    def sign_in(self, user_id: str, name: str | None = None) -> str:
        cookie = session_cookie(name or f"session-{uuid.uuid4().hex[:12]}")
        self.sessions[cookie] = user_id
        return cookie

    def sign_out(self, cookie: str) -> None:
        self.sessions.pop(cookie, None)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        assert str(request.url) == f"{WEBUI_URL}/api/v1/auths/"
        assert "authorization" not in request.headers   # cookie only: no token echo
        self.calls += 1
        if self.mode == "network":
            raise httpx.ConnectError("down", request=request)
        if self.mode == "http_500":
            return httpx.Response(500)
        cookie = request.headers.get("cookie", "")
        prefix = "token="
        user = self.sessions.get(cookie[len(prefix):]) if cookie.startswith(prefix) else None
        if user is None:
            return httpx.Response(401, json={"detail": "Not authenticated"})
        return httpx.Response(200, json={"id": user, "email": "x@example.invalid", "role": "user",
                                         "token": None, "token_type": "Bearer"})
