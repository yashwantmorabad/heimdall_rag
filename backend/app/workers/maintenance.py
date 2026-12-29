"arq cron job: trace retention purge."

from datetime import datetime, timezone

from app.core.config import get_settings
from app.db.session import AsyncSessionLocal
from app.services.tracing import purge_old_traces


async def purge_traces_cron(ctx) -> dict:
    """Delete traces past trace_retention_days.

    NOTE: arq cron jobs run only while the worker process is running.
    Operators who need a guarantee should also schedule the
    `purge-traces` CLI command (same service function) via system cron.
    """
    settings = get_settings()
    async with AsyncSessionLocal() as session:
        deleted = await purge_old_traces(
            session,
            now=datetime.now(timezone.utc),
            retention_days=settings.trace_retention_days,
        )
    return {"status": "ok", "deleted": deleted}