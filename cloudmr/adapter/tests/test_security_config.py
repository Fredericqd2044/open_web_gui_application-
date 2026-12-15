"""No production bypass: linking is disabled unless fully and explicitly configured."""

import ast
import pathlib

import pytest

from account_linking import AccountLinkService, CloudMRAuthConfig
from session_manager import SessionManager

ROOT = pathlib.Path(__file__).resolve().parents[1]
PRODUCTION_MODULES = sorted(p for p in ROOT.glob("*.py"))

FULL = {
    "CLOUDMR_LIVE_AUTH_ENABLED": "true",
    "CLOUDMR_API_BASE_URL": "https://example.invalid/Prod",
    "COGNITO_REGION": "us-east-1",
    "COGNITO_USER_POOL_ID": "us-east-1_Abc123",
    "COGNITO_APP_CLIENT_ID": "abcdefghijklmnopqrstuvwxyz",
}


def _service(monkeypatch, env):
    for key in FULL:
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    return AccountLinkService.from_config(CloudMRAuthConfig.from_env(), SessionManager())


def test_default_environment_is_disabled(monkeypatch):
    assert not _service(monkeypatch, {}).enabled


@pytest.mark.parametrize("missing", list(FULL))
def test_any_missing_setting_disables(monkeypatch, missing):
    env = {k: v for k, v in FULL.items() if k != missing}
    assert not _service(monkeypatch, env).enabled


@pytest.mark.parametrize("flag", ["false", "1", "yes", "TRUE "])
def test_live_flag_must_be_exactly_true(monkeypatch, flag):
    assert not _service(monkeypatch, {**FULL, "CLOUDMR_LIVE_AUTH_ENABLED": flag}).enabled


@pytest.mark.parametrize("override", [
    {"CLOUDMR_API_BASE_URL": "http://example.invalid/Prod"},      # HTTPS required
    {"COGNITO_USER_POOL_ID": "eu-west-1_Abc123"},                 # pool/region mismatch
    {"COGNITO_REGION": "not a region"},
])
def test_invalid_settings_disable(monkeypatch, override):
    assert not _service(monkeypatch, {**FULL, **override}).enabled


def test_complete_configuration_enables(monkeypatch):
    assert _service(monkeypatch, FULL).enabled


def test_disabled_service_never_signs_in():
    import asyncio
    from account_linking import LinkError
    service = AccountLinkService(SessionManager(), None, None)
    with pytest.raises(LinkError) as exc:
        asyncio.run(service.link_with_password("u", "e", "p"))
    assert exc.value.code == "disabled"


def test_production_code_has_no_unverified_decode_or_test_tokens():
    for path in PRODUCTION_MODULES:
        source = path.read_text()
        assert "verify_signature" not in source, path.name
        assert "mock-token" not in source and "mock-refresh" not in source, path.name
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "decode" \
                    and getattr(getattr(node.func, "value", None), "id", "") == "jwt":
                keywords = {k.arg for k in node.keywords}
                assert "algorithms" in keywords, f"{path.name}: jwt.decode without algorithms"


def test_link_server_has_no_access_log():
    source = (ROOT / "server.py").read_text()
    assert "link_app, host=\"0.0.0.0\", port=8001" in source.replace("\n", "").replace("  ", " ") \
        or "port=8001" in source
    assert "access_log=False" in source
