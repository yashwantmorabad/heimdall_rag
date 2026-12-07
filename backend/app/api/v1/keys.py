from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_scope, get_tenant_id, get_session
from app.db.models.api_key import ApiKey
from app.schemas.keys import KeyCreate
from app.services.keys import (
    KeyLimitError,
    create_api_key,
    list_api_keys,
    revoke_api_key,
    rotate_api_key,
)

router = APIRouter()

def _key_out(api_key: ApiKey) -> dict:
    return {
        "id": str(api_key.id),
        "key_prefix": api_key.key_prefix,
        "name": api_key.name,
        "scopes": list(api_key.scopes),
        "expires_at": api_key.expires_at.isoformat() if api_key.expires_at else None,
        "revoked_at": api_key.revoked_at.isoformat() if api_key.revoked_at else None,
        "last_used_at": api_key.last_used_at.isoformat() if api_key.last_used_at else None,
        "created_at": api_key.created_at.isoformat(),
    }

@router.get(
    "/keys",
    dependencies=[Depends(require_scope("admin"))],
    response_model=None,
)
async def list_keys_endpoint(
    tenant_id: UUID = Depends(get_tenant_id),
    session: AsyncSession = Depends(get_session),
):
    "List this tenant's API keys. Metadata only - no secrets."
    keys = await list_api_keys(session, tenant_id)
    return {"keys": [_key_out(k) for k in keys]}


@router.post(
    "/keys",
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_scope("admin"))],
    response_model=None,
)
async def create_key_endpoint(
    body: KeyCreate,
    tenant_id: UUID = Depends(get_tenant_id),
    session: AsyncSession = Depends(get_session),
):
    "Create a key. The full secret is returned ONCE, in this response only."
    try:
        api_key, full_key = await create_api_key(
            session, tenant_id, body.name, body.scopes, body.expires_at
        )
    except KeyLimitError as e:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "key_limit_reached", "message": str(e)},
        )
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"code": "invalid_scopes", "message": str(e)},
        )
    return {**_key_out(api_key), "key": full_key}

@router.delete(
    "/keys/{key_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_scope("admin"))],
    response_model=None,
)
async def revoke_key_endpoint(
    key_id: UUID,
    tenant_id: UUID = Depends(get_tenant_id),
    session: AsyncSession = Depends(get_session),
):
    "Revoke a key. Another tenant's key id returns 404."
    ok = await revoke_api_key(session, tenant_id, key_id)
    if not ok:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "not_found", "message": "API key not found"},
        )


@router.post(
    "/keys/{key_id}/rotate",
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_scope("admin"))],
    response_model=None,
)
async def rotate_key_endpoint(
    key_id: UUID,
    tenant_id: UUID = Depends(get_tenant_id),
    session: AsyncSession = Depends(get_session),
):
    "Rotate a key: replacement (same scopes/expiry) + revoke old, one transaction. New secret shown once."
    try:
        new_key, full_key = await rotate_api_key(session, tenant_id, key_id)
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "conflict", "message": str(e)},
        )
    if new_key is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "not_found", "message": "API key not found"},
        )
    return {**_key_out(new_key), "key": full_key}