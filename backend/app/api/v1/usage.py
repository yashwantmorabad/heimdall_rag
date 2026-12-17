from uuid import UUID
from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_tenant_id, get_session
from app.core.config import get_settings
from app.services.usage import get_month_usage

router = APIRouter()
@router.get("/usage")
async def usage_endpoint(
    tenant_id: UUID = Depends(get_tenant_id),
    session: AsyncSession = Depends(get_session),
):
    settings = get_settings()
    usage = await get_month_usage(session, tenant_id)
    quota = settings.monthly_query_quota
    return {
        "period_start": usage["period_start"].isoformat(),
        "period_end": usage["period_end"].isoformat(),
        "quota_resets_at": usage["period_end"].isoformat(),
        "queries_used": usage["queries"],
        "query_quota": quota,
        "queries_remaining": max(0, quota - usage["queries"]),
        "uploads": usage["uploads"],
        "bytes_uploaded": usage["bytes"],
    }