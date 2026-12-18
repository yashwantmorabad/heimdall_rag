from datetime import datetime, timezone
from uuid import UUID

from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models.usage_event import UsageEvent

async def record_usage(
        session: AsyncSession,
        tenant_id: UUID,
        api_key_id: UUID | None,
        kind: str,
        tokens: int | None = None,
        bytes_: int | None = None,
) -> UsageEvent:
    event = UsageEvent(
        tenant_id=tenant_id,
        api_key_id=api_key_id,
        kind=kind,
        tokens=tokens,
        bytes=bytes_,
    )
    session.add(event)
    await session.commit()
    return event

def month_bounds(now: datetime) -> tuple[datetime, datetime]:
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    end = start.replace(year=start.year + 1, month=1) if start.month == 12 else start.replace(month=start.month + 1)
    return start, end

async def get_month_usage(
        session: AsyncSession,
        tenant_id:UUID,
        now: datetime | None = None,
) -> dict:
    now = now or datetime.now(timezone.utc)
    start, end = month_bounds(now)
    stmt = select(
        func.count(UsageEvent.id).filter(UsageEvent.kind == "query"),
        func.count(UsageEvent.id).filter(UsageEvent.kind == "upload"),
        func.coalesce(func.sum(UsageEvent.bytes), 0),
    ).where(
        UsageEvent.tenant_id == tenant_id,
        UsageEvent.created_at >= start,
        UsageEvent.created_at < end,
    )
    queries, uploads, total_bytes = (await session.execute(stmt)).one()
    return {
        "queries": queries,
        "uploads": uploads,
        "bytes": total_bytes,
        "period_start": start,
        "period_end": end,
    }

class QuotaExceededError(Exception):
    def __init__(self, quota: int, used: int):
        self.quota = quota
        self.used = used
        super().__init__(f"Monthly Quota exceeded: {used} of {quota} queries used.")

async def check_query_quota(
    session: AsyncSession,
    tenant_id: UUID,
    quota: int,
    now: datetime | None = None,
) -> int:
    """Return queries used this month; raise QuotaExceededError when the quota is reached."""
    used = (await get_month_usage(session, tenant_id, now=now))["queries"]
    if used >= quota:
        raise QuotaExceededError(quota, used)
    return used