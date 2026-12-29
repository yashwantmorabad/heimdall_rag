"FastAPI dependencies: authentication, tenant resolution."

from uuid import UUID
from typing import Annotated

from fastapi import Depends, HTTPException, Header, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import get_session
from app.services.keys import authenticate_api_key
from app.db.models.api_key import ApiKey
from app.core.config import get_settings
from app.core.logging import request_id_var
from app.services.rate_limit import RateLimitExceeded, RateLimitUnavailable, check_rate_limit

async def get_api_key(
    x_api_key: Annotated[str | None, Header(alias="X-API-Key")] = None,
    session: AsyncSession = Depends(get_session),
) -> ApiKey:
    """
    Extract and validate API key from X-API-Key header.

    Returns the authenticated ApiKey model (includes tenant_id).
    Raises 401 if missing, invalid, revoked, or expired.
    """
    if not x_api_key:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "unauthorized", "message": "Missing X-API-Key header"},
        )

    api_key = await authenticate_api_key(session, x_api_key)
    if not api_key:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "unauthorized", "message": "Invalid or revoked API key"},
        )

    return api_key

def require_scope(required_scope: str):
    """
    Dependency factory: require a specific scope on the authenticated API key.
    
    Usage:
        @router.post("/documents,dependencies=[require_scope("documents")])
    """
    async def _check_scope(api_key: ApiKey = Depends(get_api_key)) -> ApiKey:
        if required_scope not in api_key.scopes:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={"code": "forbidden", "message": f"API key does not have required scope: {required_scope}."},
            )
        return api_key
    return _check_scope

async def get_tenant_id(api_key: ApiKey = Depends(get_api_key)) -> UUID:
    "Extract the tenant_id from the authenticated API key."
    return api_key.tenant_id


async def get_request_id() -> str:
    "Extract the request_id (used as trace_id) from the request context."
    rid = request_id_var.get()
    if not rid:
        raise RuntimeError("request_id not set in context")
    return rid

from fastapi import Request

async def get_redis_pool(request: Request):
    """Redis client from app state (set by the lifespan). None if it is not running."""
    return getattr(request.app.state, "redis", None)


async def rate_limit_ip(request: Request, redis=Depends(get_redis_pool)) -> None:
    """Per-IP fixed-window limit. Runs before the API key is verified."""
    settings = get_settings()
    ip = request.client.host if request.client else "unknown"
    await _enforce_rate_limit(redis, f"ip:{ip}", settings.rate_limit_per_ip_per_minute)


async def rate_limit_ip_best_effort(request: Request, redis=Depends(get_redis_pool)) -> None:
    """Per-IP limit that lets the request through when Redis is down.

    Used by key management and usage, which must stay reachable during a
    Redis outage so a leaked key can still be revoked.
    """
    settings = get_settings()
    ip = request.client.host if request.client else "unknown"
    await _enforce_rate_limit(
        redis, f"ip:{ip}", settings.rate_limit_per_ip_per_minute, fail_closed=False
    )


async def rate_limit_key(
    api_key: ApiKey = Depends(get_api_key),
    redis=Depends(get_redis_pool),
) -> None:
    """Per-API-key fixed-window limit. Runs after the key has been verified."""
    settings = get_settings()
    await _enforce_rate_limit(redis, f"key:{api_key.id}", settings.rate_limit_per_minute)


async def rate_limit_key_best_effort(
    api_key: ApiKey = Depends(get_api_key),
    redis=Depends(get_redis_pool),
) -> None:
    """Per-key limit that lets the request through when Redis is down."""
    settings = get_settings()
    await _enforce_rate_limit(
        redis, f"key:{api_key.id}", settings.rate_limit_per_minute, fail_closed=False
    )


async def _enforce_rate_limit(redis, identity: str, limit: int, fail_closed: bool = True) -> None:
    """Limiter errors as HTTP: 429 when over the limit.

    When Redis is down: 503 if fail_closed (query and uploads must not run
    unchecked), otherwise the request is allowed through.
    """
    settings = get_settings()
    try:
        await check_rate_limit(
            redis,
            identity,
            limit,
            timeout_seconds=settings.rate_limit_redis_timeout_seconds,
        )
    except RateLimitExceeded as e:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail={"code": "rate_limited", "message": str(e)},
            headers={"Retry-After": str(e.retry_after)},
        )
    except RateLimitUnavailable:
        if fail_closed:
            # Fail closed: a request must never slip through unchecked because Redis is down.
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={"code": "service_unavailable", "message": "Rate limiting is temporarily unavailable."},
            )


__all__ = [
    "get_api_key",
    "require_scope",
    "get_tenant_id",
    "get_request_id",
    "get_redis_pool",
    "rate_limit_ip",
    "rate_limit_key",
    "rate_limit_ip_best_effort",
    "rate_limit_key_best_effort",
]