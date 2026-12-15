"""Cognito ID-token verification (generated keys, mocked JWKS)."""

import asyncio
import base64
import json
import time

import jwt
import pytest

from cognito_auth import (
    CognitoConfigError, CognitoIdTokenVerifier, TokenVerificationError, VerificationUnavailable,
)
from conftest import FakeClock
from fakes import CLIENT_ID, ISSUER, POOL_ID, REGION, public_jwk, rsa_key


def run(coro):
    return asyncio.run(coro)


def make_verifier(cognito, clock=None, **kw):
    return CognitoIdTokenVerifier(REGION, POOL_ID, CLIENT_ID, transport=cognito.transport,
                                  clock=clock or FakeClock(), **kw)


def test_valid_token(cognito, verifier):
    claims = run(verifier.verify(cognito.id_token(sub="sub-123")))
    assert claims["sub"] == "sub-123" and claims["token_use"] == "id"


def test_jwks_url_and_issuer_come_from_config_only(verifier):
    assert verifier.issuer == ISSUER
    assert verifier.jwks_url == f"{ISSUER}/.well-known/jwks.json"
    assert verifier.jwks_url.startswith("https://")


def _assert_rejected(verifier, token, reason=None):
    with pytest.raises(TokenVerificationError) as exc:
        run(verifier.verify(token))
    if reason:
        assert str(exc.value) == reason


def test_invalid_signature(cognito, verifier):
    forged = cognito.id_token(key=rsa_key(7))           # signed by an attacker key, real kid
    _assert_rejected(verifier, forged, "invalid_token")


def test_tampered_payload(cognito, verifier):
    header, payload, sig = cognito.id_token(sub="victim").split(".")
    claims = json.loads(base64.urlsafe_b64decode(payload + "=="))
    claims["sub"] = "attacker"
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()
    _assert_rejected(verifier, f"{header}.{payload}.{sig}", "invalid_token")


def test_wrong_issuer(cognito, verifier):
    _assert_rejected(verifier, cognito.id_token(iss="https://cognito-idp.us-east-1.amazonaws.com/us-east-1_Other"),
                     "wrong_issuer")


@pytest.mark.parametrize("aud", ["other-client-id", ["other-client-id"]])
def test_wrong_audience(cognito, verifier, aud):
    _assert_rejected(verifier, cognito.id_token(aud=aud), "wrong_audience")


def test_access_token_rejected(cognito, verifier):
    # Cognito access tokens have token_use=access and client_id instead of aud.
    _assert_rejected(verifier, cognito.id_token(token_use="access", aud=None, client_id=CLIENT_ID))
    _assert_rejected(verifier, cognito.id_token(token_use="access"), "wrong_token_use")


def test_expired(cognito, verifier):
    now = int(time.time())
    _assert_rejected(verifier, cognito.id_token(iat=now - 7200, exp=now - 3600), "expired")


def test_issued_in_future(cognito, verifier):
    _assert_rejected(verifier, cognito.id_token(iat=int(time.time()) + 3600))


@pytest.mark.parametrize("claim", ["sub", "iss", "aud", "exp", "iat", "token_use"])
def test_missing_required_claims(cognito, verifier, claim):
    _assert_rejected(verifier, cognito.id_token(**{claim: None}))


@pytest.mark.parametrize("sub", ["", "   ", "x" * 200])
def test_invalid_sub(cognito, verifier, sub):
    _assert_rejected(verifier, cognito.id_token(sub=sub))


def test_unknown_signing_key(cognito, verifier):
    _assert_rejected(verifier, cognito.id_token(kid="kid-unknown", key=rsa_key(5)), "unknown_signing_key")


def test_missing_kid(cognito, verifier):
    token = jwt.encode({"sub": "x"}, rsa_key(1), algorithm="RS256")
    _assert_rejected(verifier, token, "missing_kid")


@pytest.mark.parametrize("alg", ["RS384", "RS512", "PS256", "ES256"])
def test_unsupported_algorithms(cognito, verifier, alg):
    if alg == "ES256":
        from cryptography.hazmat.primitives.asymmetric import ec
        token = jwt.encode({"sub": "x"}, ec.generate_private_key(ec.SECP256R1()), algorithm="ES256",
                           headers={"kid": "kid-1"})
    else:
        token = cognito.id_token(alg=alg)
    _assert_rejected(verifier, token, "unsupported_algorithm")


def test_alg_none_rejected(cognito, verifier):
    token = jwt.encode({"sub": "x", "iss": ISSUER, "aud": CLIENT_ID, "token_use": "id",
                        "iat": int(time.time()), "exp": int(time.time()) + 60},
                       None, algorithm="none", headers={"kid": "kid-1"})
    _assert_rejected(verifier, token, "unsupported_algorithm")


def test_hs256_key_confusion_rejected(cognito, verifier):
    """Signing with the *public* key as an HMAC secret must not work."""
    from cryptography.hazmat.primitives import serialization
    pem = rsa_key(1).public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    header = base64.urlsafe_b64encode(json.dumps({"alg": "HS256", "kid": "kid-1"}).encode()).rstrip(b"=")
    body = base64.urlsafe_b64encode(json.dumps({"sub": "x"}).encode()).rstrip(b"=")
    import hashlib
    import hmac
    sig = base64.urlsafe_b64encode(hmac.new(pem, header + b"." + body, hashlib.sha256).digest()).rstrip(b"=")
    _assert_rejected(verifier, (header + b"." + body + b"." + sig).decode(), "unsupported_algorithm")


@pytest.mark.parametrize("hdr", [{"jku": "https://evil.example/jwks.json"},
                                 {"x5u": "https://evil.example/cert"},
                                 {"jwk": public_jwk("kid-1", rsa_key(7))}])
def test_token_supplied_key_references_rejected(cognito, verifier, hdr):
    _assert_rejected(verifier, cognito.id_token(extra_headers=hdr), "untrusted_key_reference")
    assert cognito.jwks_calls == 0


@pytest.mark.parametrize("token", [None, "", "abc", "a.b", "x" * 9000, 123])
def test_malformed_tokens(verifier, token):
    _assert_rejected(verifier, token)


@pytest.mark.parametrize("mode", ["network", "http_500", "malformed", "huge", "no_keys"])
def test_jwks_failure_fails_closed(cognito, verifier, mode):
    cognito.jwks_mode = mode
    with pytest.raises(VerificationUnavailable):
        run(verifier.verify(cognito.id_token()))


def test_jwks_is_cached(cognito, verifier):
    for _ in range(5):
        run(verifier.verify(cognito.id_token()))
    assert cognito.jwks_calls == 1


def test_jwks_cache_expires(cognito):
    clock = FakeClock()
    v = make_verifier(cognito, clock=clock, jwks_ttl=100)
    run(v.verify(cognito.id_token()))
    clock.advance(101)
    run(v.verify(cognito.id_token()))
    assert cognito.jwks_calls == 2


def test_expired_cache_not_used_when_refetch_fails(cognito):
    clock = FakeClock()
    v = make_verifier(cognito, clock=clock, jwks_ttl=100)
    run(v.verify(cognito.id_token()))
    clock.advance(101)
    cognito.jwks_mode = "network"
    with pytest.raises(VerificationUnavailable):
        run(v.verify(cognito.id_token()))


def test_key_rotation(cognito):
    clock = FakeClock()
    v = make_verifier(cognito, clock=clock, min_refetch_interval=60)
    run(v.verify(cognito.id_token(kid="kid-1")))
    cognito.rotate("kid-2")
    clock.advance(61)
    claims = run(v.verify(cognito.id_token(kid="kid-2")))
    assert claims["token_use"] == "id" and cognito.jwks_calls == 2
    # the retired key is no longer accepted
    _assert_rejected(v, cognito.id_token(kid="kid-1", key=rsa_key(1)), "unknown_signing_key")


def test_unknown_kid_refetch_is_rate_limited(cognito):
    clock = FakeClock()
    v = make_verifier(cognito, clock=clock, min_refetch_interval=60)
    run(v.verify(cognito.id_token()))
    for i in range(10):
        _assert_rejected(v, cognito.id_token(kid=f"forged-{i}", key=rsa_key(5)), "unknown_signing_key")
    assert cognito.jwks_calls == 1


@pytest.mark.parametrize("region,pool,client", [
    ("us-east-1", "us-west-2_abc", CLIENT_ID),          # pool/region mismatch
    ("us-east-1/../x", POOL_ID, CLIENT_ID),
    ("us-east-1", "us-east-1_abc/../../evil", CLIENT_ID),
    ("us-east-1", POOL_ID, "UPPER-case!"),
    ("", POOL_ID, CLIENT_ID),
    (None, POOL_ID, CLIENT_ID),
])
def test_invalid_configuration_rejected(region, pool, client):
    with pytest.raises(CognitoConfigError):
        CognitoIdTokenVerifier(region, pool, client)
