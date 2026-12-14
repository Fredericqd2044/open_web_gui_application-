"""Focused adapter tests: no Open WebUI database, AWS access or real jobs.

Run: PYTHONPATH=backend python -m pytest backend/tests/test_cloudmr_adapter.py -q
Router tests replace the existing Open WebUI identity dependency only; production
routes always use get_verified_user. Brain HTTP is mocked with httpx.MockTransport.
"""

import asyncio
import base64
import copy
import hashlib
import importlib.util
import json
import sys
import time
import types
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient
from open_webui.utils.cloudmr_adapter import (
    AdapterError,
    ApprovalRequest,
    BrainAdapter,
    ChatRequest,
    LinkRequest,
    PageContext,
)
from pydantic import ValidationError

PAGE = {
    'appId': 'mroptimum',
    'page': 'setup',
    'setup': {
        'task': {
            'name': 'ac',
            'options': {'reconstructor': {'options': {'signal': {'id': 'signal-1'}, 'noise': {'id': 'noise-1'}}}},
        }
    },
    'selectedFileIds': ['noise-1', 'signal-1'],
    'setupRevision': 3,
    'computingUnitId': 'shared-unit',
}


def jwt(user='brain-alice', expires=None):
    claims = {'custom:userId': user, 'exp': expires if expires is not None else int(time.time()) + 3600}
    return 'header.' + base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip('=') + '.signature'


class Upstream:
    def __init__(self):
        self.requests = []
        self.chat_failure = False
        self.bad_hash = False

    def __call__(self, request):
        self.requests.append(request)
        path = request.url.path
        body = json.loads(request.content) if request.content else None
        if path.endswith('/api/auth/login'):
            return httpx.Response(
                200, json={'id_token': jwt('brain-' + body['email'].split('@')[0]), 'refresh_token': 'never-return'}
            )
        if path.endswith('/api/approval/generate'):
            canonical = copy.deepcopy(body)
            if 'fileIds' in canonical:
                canonical['fileIds'] = sorted(canonical['fileIds'])
            digest = hashlib.sha256(
                json.dumps(canonical, sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode()
            ).hexdigest()
            return httpx.Response(
                200,
                json={
                    'approval': {
                        'action': body['action'],
                        'userId': body['userId'],
                        'approvalId': 'a' * 36,
                        'timestamp': int(time.time()),
                        'expiresAt': int(time.time()) + 300,
                        'payloadHash': '0' * 64 if self.bad_hash else digest,
                        'signature': 'b' * 64,
                    }
                },
            )
        if path.endswith('/api/agent/chat'):
            if self.chat_failure:
                raise httpx.ReadTimeout('upstream uncertainty')
            return httpx.Response(
                200,
                json={
                    'message': 'Ready for review',
                    'status': 'needs_user_input',
                    'traceId': 'trace',
                    'actions': [{'type': 'apply_setup', 'payload': {'setup': PAGE['setup']}}],
                    'data': {'validation': {'status': 'needs_review'}},
                    'citations': [{'source': 'validator', 'locator': 'v:1'}],
                    'toolCalls': [{'name': 'validate_mroptimum_setup', 'status': 'success'}],
                },
            )
        if path.endswith('/api/data'):
            return httpx.Response(
                200,
                json=[
                    {
                        'id': 'f1',
                        'filename': 'noise.npy',
                        'size': 8,
                        'location': {'Key': 'private'},
                        'user_id': 'private-user',
                    }
                ],
            )
        if path.endswith('/api/computing-unit/list'):
            return httpx.Response(
                200,
                json={
                    'computingUnits': [
                        {
                            'computingUnitId': 'u1',
                            'mode': 'mode_2',
                            'status': 'active',
                            'alias': 'mine',
                            'apiKey': 'secret-key',
                            'apiEndpoint': 'https://private.example',
                            'crossAccountRoleArn': 'private-role',
                        }
                    ]
                },
            )
        if '/api/agent/jobs' in path:
            return httpx.Response(200, json={'status': 'completed', 'jobId': 'j'})
        return httpx.Response(404, json={'error': 'raw secret text must not escape'})


async def linked():
    upstream = Upstream()
    adapter = BrainAdapter('https://brain.example/Prod', httpx.MockTransport(upstream))
    await adapter.link('openwebui-alice', LinkRequest(email='alice@example.com', password='secret-password'))
    return adapter, upstream


@pytest.mark.asyncio
async def test_account_link_keeps_credentials_off_browser_and_repr():
    a, u = await linked()
    status = a.status('openwebui-alice')
    assert status['linked'] and 'token' not in json.dumps(status)
    assert not a.status('openwebui-bob')['linked']
    assert 'secret-password' not in repr(LinkRequest(email='a@b.com', password='secret-password'))
    assert 'header.' not in repr(a.connections['openwebui-alice'])
    assert not hasattr(a.connections['openwebui-alice'], 'password')


@pytest.mark.asyncio
async def test_structured_chat_and_deep_native_setup_are_preserved():
    a, u = await linked()
    response = await a.chat('openwebui-alice', ChatRequest(message='Validate', sessionId='chat-1', context=PAGE))
    assert response['actions'] and response['citations'] and response['toolCalls']
    assert response['data']['validation']['status'] == 'needs_review'
    sent = json.loads(u.requests[-1].content)
    assert sent['context']['setup'] == PAGE['setup']
    assert u.requests[-1].headers['authorization'].startswith('Bearer header.')
    assert 'principal' not in sent


@pytest.mark.asyncio
async def test_other_user_cannot_use_connection_or_approval():
    a, u = await linked()
    with pytest.raises(AdapterError, match='not_linked'):
        await a.chat('openwebui-bob', ChatRequest(message='Read', sessionId='s', context=PAGE))
    grant = await a.approve(
        'openwebui-alice',
        ApprovalRequest(action='submit_mroptimum_job', sessionId='s', context=PAGE, setup=PAGE['setup']),
    )
    await a.link('openwebui-bob', LinkRequest(email='bob@example.com', password='different'))
    with pytest.raises(AdapterError, match='approval_missing'):
        await a.chat(
            'openwebui-bob',
            ChatRequest(message='Approve', sessionId='s', context=PAGE, approvalRef=grant['approvalRef']),
        )


@pytest.mark.asyncio
async def test_approval_is_server_signed_context_bound_and_single_use():
    a, u = await linked()
    grant = await a.approve(
        'openwebui-alice',
        ApprovalRequest(action='submit_mroptimum_job', sessionId='s', context=PAGE, setup=PAGE['setup']),
    )
    assert 'signature' not in json.dumps(grant) and 'payloadHash' not in grant
    proof_body = json.loads(u.requests[-1].content)
    assert proof_body['userId'] == 'brain-alice' and proof_body['fileIds'] == PAGE['selectedFileIds']
    changed = copy.deepcopy(PAGE)
    changed['setupRevision'] = 4
    with pytest.raises(AdapterError, match='context_changed'):
        await a.chat(
            'openwebui-alice',
            ChatRequest(message='Approve', sessionId='s', context=changed, approvalRef=grant['approvalRef']),
        )
    with pytest.raises(AdapterError, match='context_changed'):
        await a.chat(
            'openwebui-alice',
            ChatRequest(message='Approve', sessionId='other-session', context=PAGE, approvalRef=grant['approvalRef']),
        )
    form = ChatRequest(message='Approve', sessionId='s', context=PAGE, approvalRef=grant['approvalRef'])
    await a.chat('openwebui-alice', form)
    sent = json.loads(u.requests[-1].content)
    assert sent['context']['submissionApproval']['userId'] == 'brain-alice' and 'approvalRef' not in sent
    with pytest.raises(AdapterError, match='approval_missing'):
        await a.chat('openwebui-alice', form)


@pytest.mark.asyncio
async def test_correction_proof_targets_candidate_but_keeps_original_context():
    a, u = await linked()
    context = copy.deepcopy(PAGE)
    context['correctionProposalId'] = 'c' * 64
    candidate = copy.deepcopy(context['setup'])
    candidate['task']['name'] = 'mr'
    grant = await a.approve(
        'openwebui-alice',
        ApprovalRequest(action='apply_setup_correction', sessionId='s', context=context, setup=candidate),
    )
    assert json.loads(u.requests[-1].content)['setup'] == candidate
    await a.chat(
        'openwebui-alice',
        ChatRequest(message='Apply approved change', sessionId='s', context=context, approvalRef=grant['approvalRef']),
    )
    sent = json.loads(u.requests[-1].content)
    assert sent['context']['setup'] == context['setup'] and 'correctionApproval' in sent['context']
    assert 'submissionApproval' not in sent['context']


@pytest.mark.asyncio
async def test_network_uncertainty_never_retries_or_reuses_approval():
    a, u = await linked()
    grant = await a.approve(
        'openwebui-alice',
        ApprovalRequest(action='submit_mroptimum_job', sessionId='s', context=PAGE, setup=PAGE['setup']),
    )
    u.chat_failure = True
    before = len(u.requests)
    form = ChatRequest(message='Submit', sessionId='s', context=PAGE, approvalRef=grant['approvalRef'])
    with pytest.raises(AdapterError, match='outcome_unknown'):
        await a.chat('openwebui-alice', form)
    assert len(u.requests) == before + 1
    with pytest.raises(AdapterError, match='approval_missing'):
        await a.chat('openwebui-alice', form)
    assert len(u.requests) == before + 1


@pytest.mark.asyncio
async def test_expiration_unlink_and_relink_invalidate_grants():
    a, u = await linked()
    grant = await a.approve(
        'openwebui-alice',
        ApprovalRequest(action='submit_mroptimum_job', sessionId='s', context=PAGE, setup=PAGE['setup']),
    )
    conn = a.connections['openwebui-alice']
    conn.grants[grant['approvalRef']].expires_at = 0
    with pytest.raises(AdapterError, match='approval_missing'):
        await a.chat(
            'openwebui-alice',
            ChatRequest(message='Submit', sessionId='s', context=PAGE, approvalRef=grant['approvalRef']),
        )
    await a.link('openwebui-alice', LinkRequest(email='other@example.com', password='secret'))
    assert not a.connections['openwebui-alice'].grants
    a.connections['openwebui-alice'].expires_at = 0
    assert not a.status('openwebui-alice')['linked']
    a.unlink('openwebui-alice')
    assert not a.connections


@pytest.mark.asyncio
async def test_catalogue_and_units_do_not_leak_storage_or_worker_credentials():
    a, u = await linked()
    files = await a.files('openwebui-alice', 'mroptimum')
    units = await a.units('openwebui-alice', 'camrie')
    assert files['files'] == [{'id': 'f1', 'filename': 'noise.npy', 'size': 8}]
    assert 'secret-key' not in json.dumps(units) and 'apiEndpoint' not in json.dumps(units)
    assert u.requests[-1].url.params['app_name'] == 'CAMRIE'


@pytest.mark.asyncio
async def test_bad_approval_hash_and_setup_never_produce_grant():
    a, u = await linked()
    u.bad_hash = True
    with pytest.raises(AdapterError, match='payload_mismatch'):
        await a.approve(
            'openwebui-alice',
            ApprovalRequest(action='submit_mroptimum_job', sessionId='s', context=PAGE, setup=PAGE['setup']),
        )
    assert not a.connections['openwebui-alice'].grants
    with pytest.raises(AdapterError, match='setup_mismatch'):
        await a.approve(
            'openwebui-alice', ApprovalRequest(action='submit_mroptimum_job', sessionId='s', context=PAGE, setup={})
        )


@pytest.mark.asyncio
async def test_unsafe_url_and_redirects_are_not_followed():
    for url in ['http://brain.example', 'https://user:password@brain.example', 'https://brain.example?token=secret']:
        with pytest.raises(ValueError):
            BrainAdapter(url)
    seen = []

    def redirect(request):
        seen.append(request)
        return httpx.Response(302, headers={'Location': 'https://attacker.example'})

    a = BrainAdapter('https://brain.example', httpx.MockTransport(redirect))
    with pytest.raises(AdapterError, match='brain_http_302'):
        await a.link('u', LinkRequest(email='a@b.com', password='secret'))
    assert len(seen) == 1


def test_strict_context_rejects_browser_credentials_and_client_principal():
    for key in ['submissionApproval', 'correctionApproval', 'userId', 'principal', 'submissionApproved']:
        with pytest.raises(ValidationError):
            PageContext.model_validate({**PAGE, key: {}})
    with pytest.raises(ValidationError):
        ChatRequest(message=' ', sessionId='s', context=PAGE)
    with pytest.raises(ValidationError):
        PageContext.model_validate({**PAGE, 'jobId': '../../not-a-job'})


@pytest.fixture
def routed_app():
    # Existing Open WebUI auth is not modified; replace its database-backed
    # dependency for this isolated route test, then restore the import table.
    auth = types.ModuleType('open_webui.utils.auth')

    def verified(request: Request):
        if request.headers.get('Authorization') != 'Bearer local-user':
            raise HTTPException(401)
        return types.SimpleNamespace(id='openwebui-alice')

    auth.get_verified_user = verified
    path = Path(__file__).resolve().parents[1] / 'open_webui/routers/cloudmr.py'
    spec = importlib.util.spec_from_file_location('_cloudmr_router_test', path)
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {'open_webui.utils.auth': auth}):
        spec.loader.exec_module(module)
    upstream = Upstream()
    module._adapter = BrainAdapter('https://brain.example/Prod', httpx.MockTransport(upstream))
    app = FastAPI()
    app.include_router(module.router, prefix='/api/v1/cloudmr')
    return TestClient(app), upstream


def test_routes_require_openwebui_auth_and_hide_password_in_422(routed_app):
    client, upstream = routed_app
    assert client.get('/api/v1/cloudmr/connection').status_code == 401
    headers = {'Authorization': 'Bearer local-user'}
    response = client.post(
        '/api/v1/cloudmr/connection',
        headers=headers,
        json={'email': 'a@b.com', 'password': 'sensitive-value', 'unknown': 'extra'},
    )
    assert response.status_code == 422 and 'sensitive-value' not in response.text
    assert not upstream.requests
    response = client.post(
        '/api/v1/cloudmr/connection', headers=headers, json={'email': 'alice@example.com', 'password': 'secret'}
    )
    assert response.status_code == 200 and response.json()['linked']
    assert 'header.' not in response.text
    assert client.get('/api/v1/cloudmr/files?app=mroptimum', headers=headers).json()['files'][0]['id'] == 'f1'
    assert client.get('/api/v1/cloudmr/jobs/../../bad', headers=headers).status_code in [404, 422]
    assert client.delete('/api/v1/cloudmr/connection', headers=headers).json() == {'linked': False}


@pytest.mark.asyncio
async def test_concurrent_use_of_one_approval_dispatches_only_once():
    a, u = await linked()
    grant = await a.approve(
        'openwebui-alice',
        ApprovalRequest(action='submit_mroptimum_job', sessionId='s', context=PAGE, setup=PAGE['setup']),
    )
    form = ChatRequest(message='Submit approved setup', sessionId='s', context=PAGE, approvalRef=grant['approvalRef'])
    replies = await asyncio.gather(
        a.chat('openwebui-alice', form), a.chat('openwebui-alice', form), return_exceptions=True
    )
    assert sum(isinstance(reply, dict) for reply in replies) == 1
    assert sum(isinstance(reply, AdapterError) for reply in replies) == 1
    assert sum(request.url.path.endswith('/api/agent/chat') for request in u.requests) == 1


@pytest.mark.asyncio
async def test_upstream_revocation_clears_the_link():
    a, _ = await linked()
    a.transport = httpx.MockTransport(lambda request: httpx.Response(401, json={'secret': 'must not escape'}))
    with pytest.raises(AdapterError, match='brain_authentication_failed'):
        await a.jobs('openwebui-alice')
    assert not a.status('openwebui-alice')['linked']


@pytest.mark.asyncio
async def test_disabled_adapter_and_multiworker_configuration(monkeypatch):
    a = BrainAdapter('')
    assert a.status('user') == {'configured': False, 'linked': False}
    with pytest.raises(AdapterError, match='not_configured'):
        await a.link('user', LinkRequest(email='a@b.com', password='secret'))
    monkeypatch.setenv('UVICORN_WORKERS', '2')
    with pytest.raises(ValueError, match='require UVICORN_WORKERS=1'):
        BrainAdapter('https://brain.example')
