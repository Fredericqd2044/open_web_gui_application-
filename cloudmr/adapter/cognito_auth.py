"""Verification of Cognito ID tokens issued to CloudMR users.

Why the ID token: CloudMR Brain's API Gateway uses a Cognito user-pool
authorizer without OAuth scopes, and its Lambdas read `custom:userId` from the
authorizer claims (functions/common/auth.py). That attribute is only present in
ID tokens, and /api/auth/login returns the ID token as both `id_token` and
`access_token`. So the adapter stores and verifies the ID token.

Everything about the issuer and keys comes from trusted configuration, never
from the token: the JWKS URL is derived from the configured region and user
pool, and `jku`/`x5u`/`jwk` headers are rejected outright.
"""

import asyncio
import json
import re
import time
from typing import Callable

import httpx
import jwt
from jwt.algorithms import RSAAlgorithm


ALGORITHM = "RS256"
# CloudMR's resource-owner ID: a UUID written once at registration
# (functions/auth/register.py) into an immutable pool attribute
# (template.yaml: userId, Mutable: false). It is NOT the Cognito `sub`.
CLOUDMR_USER_ID_CLAIM = "custom:userId"
REQUIRED_CLAIMS = ["sub", "iss", "aud", "exp", "iat", "token_use", CLOUDMR_USER_ID_CLAIM]

JWKS_CACHE_TTL_SECONDS = 3600
# On an unknown `kid`, re-fetch at most this often (key rotation without
# letting forged kids trigger a fetch on every request).
JWKS_MIN_REFETCH_INTERVAL_SECONDS = 60
JWKS_MAX_BYTES = 64 * 1024
JWKS_MAX_KEYS = 20
MAX_TOKEN_LENGTH = 8192

_REGION_RE = re.compile(r"[a-z]{2}(?:-gov)?-[a-z]+-\d{1,2}")
_POOL_SUFFIX_RE = re.compile(r"[A-Za-z0-9]{1,55}")
_CLIENT_ID_RE = re.compile(r"[a-z0-9]{1,128}")
_IDENTITY_RE = re.compile(r"[A-Za-z0-9._@+:-]{1,128}")


class CognitoConfigError(ValueError):
    pass


class TokenVerificationError(Exception):
    """The token is invalid, forged, expired or not meant for us."""


class VerificationUnavailable(Exception):
    """Verification could not be completed (e.g. JWKS unreachable). Fail closed."""


class CognitoIdTokenVerifier:
    def __init__(
        self,
        region: str,
        user_pool_id: str,
        app_client_id: str,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], float] = time.monotonic,
        jwks_ttl: float = JWKS_CACHE_TTL_SECONDS,
        min_refetch_interval: float = JWKS_MIN_REFETCH_INTERVAL_SECONDS,
    ):
        if not isinstance(region, str) or not _REGION_RE.fullmatch(region):
            raise CognitoConfigError("Invalid Cognito region")
        prefix = f"{region}_"
        if (
            not isinstance(user_pool_id, str)
            or not user_pool_id.startswith(prefix)
            or not _POOL_SUFFIX_RE.fullmatch(user_pool_id[len(prefix):])
        ):
            raise CognitoConfigError("Invalid Cognito user pool ID for region")
        if not isinstance(app_client_id, str) or not _CLIENT_ID_RE.fullmatch(app_client_id):
            raise CognitoConfigError("Invalid Cognito app client ID")

        self.issuer = f"https://cognito-idp.{region}.amazonaws.com/{user_pool_id}"
        self.jwks_url = f"{self.issuer}/.well-known/jwks.json"
        self.client_id = app_client_id

        self._transport = transport
        self._clock = clock
        self._ttl = jwks_ttl
        self._min_refetch = min_refetch_interval

        self._keys: dict[str, object] = {}
        self._fetched_at: float | None = None
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------------ JWKS

    async def _fetch_jwks(self) -> dict[str, object]:
        try:
            async with httpx.AsyncClient(
                transport=self._transport, timeout=5.0, follow_redirects=False
            ) as client:
                response = await client.get(self.jwks_url)
        except httpx.HTTPError:
            raise VerificationUnavailable("jwks_unreachable") from None

        if response.status_code != 200:
            raise VerificationUnavailable(f"jwks_http_{response.status_code}")
        if len(response.content) > JWKS_MAX_BYTES:
            raise VerificationUnavailable("jwks_too_large")
        try:
            document = response.json()
            entries = document["keys"]
            if not isinstance(entries, list):
                raise TypeError
        except (ValueError, KeyError, TypeError):
            raise VerificationUnavailable("jwks_malformed") from None

        keys: dict[str, object] = {}
        for entry in entries[:JWKS_MAX_KEYS]:
            if (
                not isinstance(entry, dict)
                or entry.get("kty") != "RSA"
                or entry.get("alg", ALGORITHM) != ALGORITHM
                or entry.get("use", "sig") != "sig"
                or not isinstance(entry.get("kid"), str)
            ):
                continue
            try:
                keys[entry["kid"]] = RSAAlgorithm.from_jwk(json.dumps(entry))
            except (ValueError, TypeError, KeyError, jwt.InvalidKeyError):
                continue
        if not keys:
            raise VerificationUnavailable("jwks_has_no_usable_keys")
        return keys

    async def _get_key(self, kid: str):
        async with self._lock:
            now = self._clock()
            fresh = self._fetched_at is not None and now - self._fetched_at < self._ttl

            if fresh and kid in self._keys:
                return self._keys[kid]

            # Unknown kid with a fresh cache: allow a rotation re-fetch, but
            # rate-limited so forged kids cannot hammer the JWKS endpoint.
            if fresh and now - self._fetched_at < self._min_refetch:
                raise TokenVerificationError("unknown_signing_key")

            # Fetch failure propagates as VerificationUnavailable; an expired
            # cache is never used as a fallback (fail closed).
            self._keys = await self._fetch_jwks()
            self._fetched_at = now

            if kid not in self._keys:
                raise TokenVerificationError("unknown_signing_key")
            return self._keys[kid]

    # ----------------------------------------------------------------- verify

    async def verify(self, token: str) -> dict:
        """Return verified claims of a Cognito ID token, or raise."""
        if not isinstance(token, str) or not token or len(token) > MAX_TOKEN_LENGTH:
            raise TokenVerificationError("malformed_token")
        try:
            header = jwt.get_unverified_header(token)
        except jwt.InvalidTokenError:
            raise TokenVerificationError("malformed_token") from None

        if header.get("alg") != ALGORITHM:
            raise TokenVerificationError("unsupported_algorithm")
        if any(h in header for h in ("jku", "x5u", "jwk", "x5c")):
            raise TokenVerificationError("untrusted_key_reference")
        kid = header.get("kid")
        if not isinstance(kid, str) or not kid:
            raise TokenVerificationError("missing_kid")

        key = await self._get_key(kid)

        try:
            claims = jwt.decode(
                token,
                key,
                algorithms=[ALGORITHM],
                audience=self.client_id,
                issuer=self.issuer,
                options={"require": REQUIRED_CLAIMS},
            )
        except jwt.ExpiredSignatureError:
            raise TokenVerificationError("expired") from None
        except jwt.InvalidAudienceError:
            raise TokenVerificationError("wrong_audience") from None
        except jwt.InvalidIssuerError:
            raise TokenVerificationError("wrong_issuer") from None
        except jwt.MissingRequiredClaimError as exc:
            if exc.claim == CLOUDMR_USER_ID_CLAIM:
                raise TokenVerificationError("missing_cloudmr_user_id") from None
            raise TokenVerificationError("missing_claim") from None
        except jwt.InvalidTokenError:
            raise TokenVerificationError("invalid_token") from None

        # Cognito ID tokens carry exactly one audience (a string). PyJWT also
        # accepts a list that merely *contains* ours; refuse that.
        if claims.get("aud") != self.client_id:
            raise TokenVerificationError("wrong_audience")
        if claims.get("token_use") != "id":
            raise TokenVerificationError("wrong_token_use")
        sub = claims.get("sub")
        if not isinstance(sub, str) or not _IDENTITY_RE.fullmatch(sub):
            raise TokenVerificationError("invalid_sub")
        cloudmr_user_id = claims.get(CLOUDMR_USER_ID_CLAIM)
        if not isinstance(cloudmr_user_id, str) or not _IDENTITY_RE.fullmatch(cloudmr_user_id):
            raise TokenVerificationError("invalid_cloudmr_user_id")
        exp = claims.get("exp")
        if isinstance(exp, bool) or not isinstance(exp, (int, float)):
            raise TokenVerificationError("invalid_exp")

        return claims
