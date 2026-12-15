
import httpx
from dataclasses import dataclass, field
from uuid import uuid4


# CloudMR Brain's AgentRequest.message limit (agents/CloudMRBrain contracts.py).
MAX_MESSAGE_CHARS = 8000


class BrainAPIError(Exception):
    """Error code only; never carries tokens, passwords or response bodies."""

    def __init__(self, code: str, status_code: int | None = None):
        super().__init__(code)
        self.code = code
        self.status_code = status_code


@dataclass(frozen=True, repr=False)
class TokenResult:
    """Tokens from /api/auth/login or /api/auth/refresh.

    Only the ID token (what Brain's authorizer expects) and the refresh token
    are kept. The response's raw Cognito `auth_response` and its duplicate
    `access_token` field are deliberately discarded.
    """
    id_token: str = field(repr=False)
    refresh_token: str | None = field(default=None, repr=False)

    def __repr__(self) -> str:
        return "TokenResult(id_token=<redacted>, refresh_token=<redacted>)"


def _token_result(response) -> TokenResult:
    if not isinstance(response, dict):
        raise BrainAPIError("invalid_auth_response")
    id_token = response.get("id_token")
    refresh_token = response.get("refresh_token")
    if not isinstance(id_token, str) or not id_token:
        # e.g. a Cognito challenge (MFA, NEW_PASSWORD_REQUIRED): no tokens issued.
        raise BrainAPIError("missing_id_token")
    if refresh_token is not None and (not isinstance(refresh_token, str) or not refresh_token):
        raise BrainAPIError("invalid_refresh_token")
    return TokenResult(id_token=id_token, refresh_token=refresh_token)


class BrainClient:
    def __init__(self, base_url: str, transport=None, agent_calls_enabled: bool = False):
        if not base_url.startswith("https://"):
            raise ValueError("HTTPS is required")

        self.base_url = base_url.rstrip("/")
        self.transport = transport
        # Fail closed: /api/agent/chat is refused unless a caller explicitly
        # builds a client for it. Sign-in clients are built without it.
        self.agent_calls_enabled = agent_calls_enabled is True

    async def _request(self, path, body, token=None, *, method="POST", params=None):
        headers = {"Content-Type": "application/json"}

        if token:
            headers["Authorization"] = f"Bearer {token}"

        try:
            async with httpx.AsyncClient(
                timeout=90.0,
                transport=self.transport,
                follow_redirects=False,
            ) as client:
                if method == "GET":
                    response = await client.get(
                        f"{self.base_url}{path}", params=params, headers=headers,
                    )
                else:
                    response = await client.post(
                        f"{self.base_url}{path}",
                        json=body,
                        headers=headers,
                    )

                response.raise_for_status()
                return response.json()

        except httpx.HTTPStatusError as exc:
            raise BrainAPIError(
                f"HTTP_{exc.response.status_code}",
                status_code=exc.response.status_code,
            ) from None

        except httpx.RequestError:
            raise BrainAPIError(
                "network_or_timeout_no_automatic_retry"
            ) from None

        except ValueError:
            raise BrainAPIError("invalid_json_response") from None

    async def login(self, email: str, password: str):
        response = await self._request(
            "/api/auth/login",
            {
                "email": email,
                "password": password,
            },
        )

        if not isinstance(response, dict) or not response.get("id_token"):
            raise BrainAPIError("missing_id_token")

        return response["id_token"]

    async def login_tokens(self, email: str, password: str) -> TokenResult:
        """POST /api/auth/login (email or display username + password)."""
        response = await self._request(
            "/api/auth/login",
            {"email": email, "password": password},
        )
        return _token_result(response)

    async def refresh_tokens(self, refresh_token: str) -> TokenResult:
        """POST /api/auth/refresh. A new refresh token is optional (Cognito
        usually does not rotate it); the caller keeps the old one if absent."""
        response = await self._request(
            "/api/auth/refresh",
            {"refresh_token": refresh_token},
        )
        return _token_result(response)

    # ------------------------------------------------------------- uploads
    # The existing CloudMR multipart upload API (functions/multipart_uploads):
    # initiate registers the data record and returns presigned part URLs;
    # the browser PUTs the parts to S3; finalize completes the S3 upload.

    async def upload_initiate(self, token: str, *, filename: str, filetype: str,
                              filesize: int, filemd5: str, cloudapp_name: str) -> dict:
        """POST /api/upload_initiate. Returns the raw response; the caller verifies it."""
        response = await self._request(
            "/api/upload_initiate",
            {"filename": filename, "filetype": filetype, "filesize": filesize,
             "filemd5": filemd5, "cloudapp_name": cloudapp_name},
            token,
        )
        if not isinstance(response, dict):
            raise BrainAPIError("invalid_upload_initiate_response")
        return response

    async def upload_finalize(self, token: str, *, upload_id: str, key: str,
                              parts: list[dict]) -> dict:
        """POST /api/upload_finalize (completes the S3 multipart upload)."""
        response = await self._request(
            "/api/upload_finalize",
            {"uploadId": upload_id, "Key": key, "parts": parts},
            token,
        )
        if not isinstance(response, dict):
            raise BrainAPIError("invalid_upload_finalize_response")
        return response

    async def list_data(self, token: str, cloudapp_name: str) -> list:
        """GET /api/data?cloudapp_name=... (the caller's files, plus demo files)."""
        response = await self._request(
            "/api/data", None, token, method="GET", params={"cloudapp_name": cloudapp_name},
        )
        if not isinstance(response, list):
            raise BrainAPIError("invalid_data_list_response")
        return response

    async def chat(
        self,
        message: str,
        token: str,
        session_id: str,
        app_id: str = "mroptimum",
        page: str = "jobs",
        file_ids: list[str] | None = None,
    ):
        """POST /api/agent/chat with only the latest user message.

        The conversation history lives in CloudMR Brain's memory under
        `session_id`; it is never resent from here. The context carries no
        setup and never a submission approval: this client cannot approve or
        submit anything (page "jobs" also avoids unrequested setup validation).
        `file_ids` (CloudMR data IDs of files the user attached to this
        message, ownership already verified) go to context.selectedFileIds.
        """
        if not self.agent_calls_enabled:
            # Checked before any network access.
            raise BrainAPIError("agent_calls_disabled")
        if not isinstance(message, str) or not message.strip():
            raise BrainAPIError("empty_message")
        if len(message) > MAX_MESSAGE_CHARS:
            raise BrainAPIError("message_too_long")
        if not isinstance(session_id, str) or not 1 <= len(session_id) <= 128:
            raise BrainAPIError("invalid_session_id")

        if file_ids is not None and (
            not isinstance(file_ids, list) or len(file_ids) > 100
            or not all(isinstance(f, str) and 1 <= len(f) <= 128 for f in file_ids)
        ):
            raise BrainAPIError("invalid_file_ids")

        body = {
            "message": message,
            "sessionId": session_id,
            "context": {"appId": app_id, "page": page, "jobId": None},
        }
        if file_ids:
            body["context"]["selectedFileIds"] = list(file_ids)

        response = await self._request(
            "/api/agent/chat",
            body,
            token,
        )

        if (
            not isinstance(response, dict)
            or not isinstance(response.get("message"), str)
            or not isinstance(response.get("traceId"), str)
            or response.get("status") not in (
                "complete",
                "needs_user_input",
                "failed",
            )
        ):
            raise BrainAPIError("invalid_brain_response")

        return response

    @staticmethod
    def new_session():
        return str(uuid4())
