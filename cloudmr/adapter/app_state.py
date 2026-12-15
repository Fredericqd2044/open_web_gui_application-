"""Process-wide singletons shared by the chat API (main.py) and the
account-linking page (link_app.py). Both run in ONE process (server.py)
because all CloudMR credentials live in this process's memory."""

import logging
import os
from urllib.parse import urlsplit

from account_linking import AccountLinkService, CloudMRAuthConfig
from brain_client import BrainClient
from cloudmr_uploads import DEFAULT_CLOUDAPP_NAME, DEFAULT_MAX_UPLOAD_BYTES, UploadStore
from session_manager import SessionManager
from webui_identity import WebUIIdentityVerifier


def _origin(value: str, name: str = "CLOUDMR_LINK_PUBLIC_ORIGIN",
            example: str = "http://127.0.0.1:8001") -> str:
    parts = urlsplit(value)
    if (
        parts.scheme not in ("http", "https") or not parts.netloc or parts.path not in ("", "/")
        or parts.query or parts.fragment or "@" in parts.netloc
    ):
        raise RuntimeError(f"{name} must be an origin like {example}")
    return f"{parts.scheme}://{parts.netloc}"


# Each adapter instance serves exactly ONE Open WebUI instance. The three
# settings below must name that same instance; the defaults are the original
# deployment (Open WebUI on 127.0.0.1:3000, this page on 127.0.0.1:8001).
#
# Where the browser reaches the linking page (published on localhost only).
# Its host must be the host the browser uses for that Open WebUI, so the
# browser sends that instance's session cookie here (cookies ignore ports).
LINK_PUBLIC_ORIGIN = _origin(os.getenv("CLOUDMR_LINK_PUBLIC_ORIGIN", "http://127.0.0.1:8001"))
# Open WebUI's internal address on the private Docker network; the browser
# session cookie is checked against this instance only.
OPEN_WEBUI_INTERNAL_URL = os.getenv("OPEN_WEBUI_INTERNAL_URL", "http://cloudmr-webui:8080")
# Where the user signs in to that Open WebUI (shown on the linking page only).
OPEN_WEBUI_PUBLIC_URL = _origin(
    os.getenv("OPEN_WEBUI_PUBLIC_URL", "http://127.0.0.1:3000"),
    "OPEN_WEBUI_PUBLIC_URL", "http://127.0.0.1:3000",
)

_config = CloudMRAuthConfig.from_env()

session_manager = SessionManager()
link_service = AccountLinkService.from_config(_config, session_manager)
webui_identity = WebUIIdentityVerifier(OPEN_WEBUI_INTERNAL_URL)


def build_agent_client(config: CloudMRAuthConfig, service: AccountLinkService) -> BrainClient | None:
    """The chat client for POST /api/agent/chat, or None (replies stay mock).

    Off by default. Needs CLOUDMR_BRAIN_CALLS_ENABLED=true (exactly) AND working
    CloudMR sign-in, because the call is authorized by the user's own verified
    ID token against the same CLOUDMR_API_BASE_URL. Chat only: this build never
    sends a submission approval, so no job can be submitted through it.
    """
    if not config.brain_calls_requested or not service.enabled:
        return None
    return BrainClient(config.api_base_url, agent_calls_enabled=True)


agent_client = build_agent_client(_config, link_service)
BRAIN_CALLS_ENABLED = agent_client is not None


def _positive_int_env(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except ValueError:
        raise RuntimeError(f"{name} must be a positive integer") from None
    if value <= 0:
        raise RuntimeError(f"{name} must be a positive integer")
    return value


def build_upload_client(config: CloudMRAuthConfig, service: AccountLinkService) -> BrainClient | None:
    """Client for the CloudMR upload API, or None (.dat uploads refused).

    Off by default. Needs CLOUDMR_UPLOADS_ENABLED=true AND working CloudMR
    sign-in: every call is authorized by the user's own verified ID token.
    This client is built without agent calls.
    """
    if not config.uploads_requested or not service.enabled:
        return None
    return BrainClient(config.api_base_url)


# CloudMR app the files are registered under (Brain's MR Optimum inputs).
UPLOAD_CLOUDAPP_NAME = os.getenv("CLOUDMR_UPLOAD_CLOUDAPP_NAME") or DEFAULT_CLOUDAPP_NAME
UPLOAD_MAX_BYTES = _positive_int_env("CLOUDMR_UPLOAD_MAX_BYTES", DEFAULT_MAX_UPLOAD_BYTES)
upload_client = build_upload_client(_config, link_service)
UPLOADS_ENABLED = upload_client is not None
upload_store = UploadStore()


def log_startup_status(logger: logging.Logger) -> None:
    logger.info(
        "Instance: Open WebUI %s (checked at %s), linking page %s",
        OPEN_WEBUI_PUBLIC_URL, OPEN_WEBUI_INTERNAL_URL, LINK_PUBLIC_ORIGIN,
    )
    logger.info("%s", link_service.status())
    if agent_client is not None:
        logger.info("CloudMR Brain calls: enabled (chat only, no job submission) api=%s/api/agent/chat",
                    agent_client.base_url)
    else:
        logger.info("CloudMR Brain calls: disabled (replies are mock)")
        if _config.brain_calls_requested:
            logger.error(
                "CLOUDMR_BRAIN_CALLS_ENABLED=true ignored: CloudMR sign-in is not configured "
                "(CLOUDMR_LIVE_AUTH_ENABLED and the API/Cognito settings are required)"
            )
    if upload_client is not None:
        logger.info("CloudMR .dat uploads: enabled (app=%r, max %d MB) api=%s/api/upload_initiate",
                    UPLOAD_CLOUDAPP_NAME, UPLOAD_MAX_BYTES // (1024 * 1024), upload_client.base_url)
    else:
        logger.info("CloudMR .dat uploads: disabled (.dat attachments are refused)")
        if _config.uploads_requested:
            logger.error("CLOUDMR_UPLOADS_ENABLED=true ignored: CloudMR sign-in is not configured")
