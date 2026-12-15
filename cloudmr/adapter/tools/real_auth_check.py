"""Interactive, read-only check of REAL CloudMR authentication for one adapter instance.

Run it yourself in a terminal (it needs a TTY for the hidden password prompt):

    docker run --rm -it --env-file .env.dev \
      -v "$PWD/tools/real_auth_check.py":/check.py:ro \
      --entrypoint python cloudmr-adapter:test /check.py

What it does, using the same adapter code as the linking page:
  1. POST {CLOUDMR_API_BASE_URL}/api/auth/login with the email and password you type
  2-3. reports whether CloudMR/Cognito accepted them and returned an ID token
  4. verifies the ID token exactly as the adapter does (RS256 via the pool's JWKS,
     issuer, exact audience, token_use=id, custom:userId)
  5. shows the identity mapping as fingerprints (sha256 prefixes), never raw values
  then calls ONE read-only Brain API route, GET /api/auth/profile (a single
  DynamoDB get_item for your own user), with the header the adapter would send,
  to prove the deployed API Gateway authorizer accepts the token.

It never prints, logs or stores the password or any token, never calls the agent
(/api/agent/*), never submits jobs, and keeps nothing after it exits. Refresh
tokens returned by CloudMR are discarded unused.
"""

import asyncio
import getpass
import hashlib
import os
import sys

import httpx
import jwt

sys.path.insert(0, "/app")
from brain_client import BrainAPIError, BrainClient          # noqa: E402
from cognito_auth import (                                    # noqa: E402
    CLOUDMR_USER_ID_CLAIM, CognitoIdTokenVerifier, TokenVerificationError, VerificationUnavailable,
)


def fp(value: str) -> str:
    return "#" + hashlib.sha256(value.encode()).hexdigest()[:10]


def step(n, text, ok=True):
    print(f"[{'ok' if ok else 'FAIL'}] {n}. {text}")


async def main() -> int:
    base = os.environ["CLOUDMR_API_BASE_URL"].rstrip("/")
    region, pool, client_id = (os.environ[k] for k in ("COGNITO_REGION", "COGNITO_USER_POOL_ID", "COGNITO_APP_CLIENT_ID"))
    print(f"CloudMR API : {base}\nCognito pool: {pool}  app client: {client_id}\n")

    identifier = input("CloudMR email or username: ").strip()
    password = getpass.getpass("CloudMR password (hidden): ")
    if not identifier or not password:
        print("Nothing entered."); return 2

    # 1-3: real sign-in through the deployed login endpoint
    try:
        tokens = await BrainClient(base).login_tokens(identifier, password)
    except BrainAPIError as exc:
        del password
        meaning = {404: "no such account in THIS deployment's user pool (Cognito UserNotFoundException)",
                   401: "account exists, password rejected (Cognito NotAuthorizedException)",
                   400: "request rejected (missing fields)",
                   500: "server error / Cognito challenge (e.g. password change or MFA required)"}
        step(1, f"request reached CloudMR: HTTP {exc.status_code}", exc.status_code is not None)
        step(2, f"Cognito did not accept the sign-in: {meaning.get(exc.status_code, exc.code)}", False)
        return 1
    del password
    step(1, "request reached CloudMR /api/auth/login")
    step(2, "Cognito accepted the credentials")
    step(3, f"ID token returned (refresh token {'returned, discarded unused' if tokens.refresh_token else 'not returned'})")

    # 4: the adapter's own verification
    header = jwt.get_unverified_header(tokens.id_token)
    try:
        claims = await CognitoIdTokenVerifier(region, pool, client_id).verify(tokens.id_token)
    except (TokenVerificationError, VerificationUnavailable) as exc:
        step(4, f"adapter token verification failed: {exc}", False)
        return 1
    step(4, f"token verified: alg={header.get('alg')} kid={header.get('kid')} issuer=ok audience=ok token_use=id")

    # 5: identity mapping
    sub, cmr_uid = claims["sub"], claims[CLOUDMR_USER_ID_CLAIM]
    step(5, f"identity: cognito_sub={fp(sub)} custom:userId={fp(cmr_uid)} "
            f"(token valid for {int(claims['exp'] - claims['iat'])} s)")

    # Phase 4 probe: one read-only authorized Brain API call, adapter-style header
    async with httpx.AsyncClient(timeout=15) as client:
        r = await client.get(f"{base}/api/auth/profile", headers={"Authorization": f"Bearer {tokens.id_token}"})
    ok = r.status_code == 200
    detail = f"HTTP {r.status_code}"
    if ok:
        try:
            body = r.json()
            data = body.get("data", body) if isinstance(body, dict) else {}
            prof_uid = data.get("userId") if isinstance(data, dict) else None
            detail += f", profile fields: {sorted(data)[:12] if isinstance(data, dict) else type(data).__name__}"
            if prof_uid is not None:
                detail += f", profile userId matches custom:userId: {'yes' if prof_uid == cmr_uid else 'NO'}"
        except ValueError:
            detail += ", body not JSON"
    step("API", f"GET /api/auth/profile with 'Authorization: Bearer <ID token>' -> {detail}", ok)
    print("\nNothing was stored. Tokens are discarded when this exits. No agent or job endpoint was called.")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
