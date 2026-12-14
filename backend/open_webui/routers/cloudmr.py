"""Authenticated local adapter routes. Brain remains the authority for all actions."""

from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from open_webui.utils.auth import get_verified_user
from open_webui.utils.cloudmr_adapter import (
    AdapterError,
    ApprovalRequest,
    BrainAdapter,
    ChatRequest,
    LinkRequest,
)


class SafeValidationRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def safe_handler(request):
            try:
                return await handler(request)
            except RequestValidationError as error:
                # FastAPI's default 422 includes rejected input, possibly a password.
                return JSONResponse(
                    status_code=422,
                    content={
                        'detail': [
                            {'loc': list(item['loc']), 'type': item['type'], 'msg': item['msg']}
                            for item in error.errors()
                        ]
                    },
                )

        return safe_handler


router = APIRouter(route_class=SafeValidationRoute)
_adapter = None


async def get_adapter():
    global _adapter
    if _adapter is None:
        try:
            _adapter = BrainAdapter()
        except ValueError:
            raise HTTPException(status_code=503, detail={'code': 'invalid_brain_adapter_configuration'}) from None
    return _adapter


async def invoke(awaitable):
    try:
        return await awaitable
    except AdapterError as error:
        raise HTTPException(status_code=error.status, detail={'code': error.code}) from None


@router.get('/connection')
async def connection(user=Depends(get_verified_user), adapter=Depends(get_adapter)):
    return adapter.status(user.id)


@router.post('/connection')
async def link(form: LinkRequest, user=Depends(get_verified_user), adapter=Depends(get_adapter)):
    return await invoke(adapter.link(user.id, form))


@router.delete('/connection')
async def unlink(user=Depends(get_verified_user), adapter=Depends(get_adapter)):
    return adapter.unlink(user.id)


@router.post('/chat')
async def chat(form: ChatRequest, user=Depends(get_verified_user), adapter=Depends(get_adapter)):
    return await invoke(adapter.chat(user.id, form))


@router.post('/approvals')
async def approve(form: ApprovalRequest, user=Depends(get_verified_user), adapter=Depends(get_adapter)):
    return await invoke(adapter.approve(user.id, form))


@router.get('/files')
async def files(app: Literal['camrie', 'mroptimum'], user=Depends(get_verified_user), adapter=Depends(get_adapter)):
    return await invoke(adapter.files(user.id, app))


@router.get('/computing-units')
async def units(app: Literal['camrie', 'mroptimum'], user=Depends(get_verified_user), adapter=Depends(get_adapter)):
    return await invoke(adapter.units(user.id, app))


@router.get('/jobs')
async def jobs(user=Depends(get_verified_user), adapter=Depends(get_adapter)):
    return await invoke(adapter.jobs(user.id))


@router.get('/jobs/{job_id}')
async def job(job_id: UUID, user=Depends(get_verified_user), adapter=Depends(get_adapter)):
    return await invoke(adapter.jobs(user.id, str(job_id)))
