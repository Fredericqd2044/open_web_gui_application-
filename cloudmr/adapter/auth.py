import os
import secrets
from pathlib import Path

from dotenv import load_dotenv
from fastapi import HTTPException, Security
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials


load_dotenv(Path(__file__).resolve().parent / ".env")

ADAPTER_API_KEY = os.getenv("ADAPTER_API_KEY")

if not ADAPTER_API_KEY:
    raise RuntimeError("ADAPTER_API_KEY is not configured")


bearer_scheme = HTTPBearer(auto_error=False)


def verify_adapter_key(
    credentials: HTTPAuthorizationCredentials | None = Security(
        bearer_scheme
    ),
):
    if credentials is None:
        raise HTTPException(
            status_code=401,
            detail="Missing API key",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if not secrets.compare_digest(
        credentials.credentials.encode("utf-8"),
        ADAPTER_API_KEY.encode("utf-8"),
    ):
        raise HTTPException(
            status_code=401,
            detail="Invalid API key",
            headers={"WWW-Authenticate": "Bearer"},
        )

    return True


import jwt
from fastapi import Request, Depends

JWT_SECRET = os.getenv("FORWARD_USER_INFO_HEADER_JWT_SECRET")


def verify_webui_identity(
    request: Request,
    _authorized: bool = Depends(verify_adapter_key),
):
    if not JWT_SECRET:
        raise HTTPException(
            status_code=503,
            detail="JWT verification not configured",
        )

    token = request.headers.get("X-OpenWebUI-User-Jwt")

    if not token:
        raise HTTPException(
            status_code=401,
            detail="Missing Open WebUI identity",
        )

    try:
        claims = jwt.decode(
            token,
            JWT_SECRET,
            algorithms=["HS256"],
            issuer="open-webui",
            options={
                "require": ["sub", "iss", "iat", "exp"]
            },
        )

    except jwt.ExpiredSignatureError:
        raise HTTPException(
            status_code=401,
            detail="Identity token expired",
        ) from None

    except jwt.InvalidTokenError:
        raise HTTPException(
            status_code=401,
            detail="Invalid identity token",
        ) from None

    user_id = claims.get("sub")

    if not isinstance(user_id, str) or not user_id.strip():
        raise HTTPException(
            status_code=401,
            detail="Invalid user identity",
        )

    return {
        "user_id": user_id,
        "email": claims.get("email"),
        "name": claims.get("name"),
        "role": claims.get("role"),
    }
