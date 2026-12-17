from contextlib import asynccontextmanager
from fastapi import FastAPI, Depends
from fastapi.openapi.utils import get_openapi

from app.core.queue import redis_lifespan
from app.api.v1 import documents as documents_router
from app.api.v1 import query as query_router
from app.api.v1 import keys as keys_router
from app.api.v1 import usage as usage_router
from app.api.deps import (
    rate_limit_ip,
    rate_limit_ip_best_effort,
    rate_limit_key,
    rate_limit_key_best_effort,
)

@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup: Redis pool initialized via redis_lifespan
    async with redis_lifespan(app):
        yield
    # Shutdown: redis_lifespan closes pool


app = FastAPI(title="Heimdall", version="0.1.0", lifespan=lifespan)

# Query and uploads fail closed when Redis is down (they would burn LLM and
# worker time unchecked). Key management and usage stay reachable so a leaked
# key can still be revoked during an outage - their limits are best effort.
RATE_LIMIT_DEPS = [Depends(rate_limit_ip), Depends(rate_limit_key)]
RATE_LIMIT_DEPS_BEST_EFFORT = [
    Depends(rate_limit_ip_best_effort),
    Depends(rate_limit_key_best_effort),
]

app.include_router(keys_router.router, prefix="/v1", dependencies=RATE_LIMIT_DEPS_BEST_EFFORT)
app.include_router(documents_router.router, prefix="/v1", dependencies=RATE_LIMIT_DEPS)
app.include_router(query_router.router, prefix="/v1", dependencies=RATE_LIMIT_DEPS)
app.include_router(usage_router.router, prefix="/v1", dependencies=RATE_LIMIT_DEPS_BEST_EFFORT)

# Add API Key security scheme to OpenAPI schema
def custom_openapi():
    if app.openapi_schema:
        return app.openapi_schema
    openapi_schema = get_openapi(
        title=app.title,
        version=app.version,
        routes=app.routes,
    )
    openapi_schema["components"]["securitySchemes"] = {
        "ApiKeyAuth": {
            "type": "apiKey",
            "in": "header",
            "name": "X-API-Key"
        }
    }
    app.openapi_schema = openapi_schema
    return app.openapi_schema

app.openapi = custom_openapi

@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}
