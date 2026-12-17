from datetime import datetime, timezone
from uuid import UUID

import pytest
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.db.models.tenant import Tenant
from app.db.models.usage_event import UsageEvent
from app.services.usage import get_month_usage, record_usage, QuotaExceededError, check_query_quota

TENANT_A = UUID("aaaaaaaa-0000-0000-0000-000000000001")
TENANT_B = UUID("bbbbbbbb-0000-0000-0000-000000000002")
NOW = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)


@pytest.fixture
async def tenants(db_session):
    """Create two tenants that can own usage events."""
    await db_session.execute(
        pg_insert(Tenant).values([
            {"id": TENANT_A, "name": "usage-tenant-a"},
            {"id": TENANT_B, "name": "usage-tenant-b"},
        ]).on_conflict_do_nothing(index_elements=["id"])
    )
    await db_session.commit()
    return TENANT_A, TENANT_B


def _event(tenant_id, kind, created_at, bytes_=None):
    """Build a usage event row with an explicit timestamp (fake clock)."""
    return UsageEvent(
        tenant_id=tenant_id,
        api_key_id=None,
        kind=kind,
        tokens=None,
        bytes=bytes_,
        created_at=created_at,
    )


class TestRecordUsage:
    async def test_records_query_event(self, db_session, tenants):
        tenant_id, _ = tenants
        await record_usage(db_session, tenant_id, None, "query")

        rows = (await db_session.execute(select(UsageEvent))).scalars().all()
        assert len(rows) == 1
        assert rows[0].kind == "query"
        assert rows[0].tenant_id == tenant_id
        assert rows[0].tokens is None
        assert rows[0].bytes is None

    async def test_records_upload_event_with_bytes(self, db_session, tenants):
        tenant_id, _ = tenants
        await record_usage(db_session, tenant_id, None, "upload", bytes_=1234)

        row = (await db_session.execute(select(UsageEvent))).scalar_one()
        assert row.kind == "upload"
        assert row.bytes == 1234


class TestGetMonthUsage:
    async def test_counts_queries_uploads_and_bytes(self, db_session, tenants):
        tenant_id, _ = tenants
        db_session.add_all([
            _event(tenant_id, "query", NOW),
            _event(tenant_id, "query", NOW),
            _event(tenant_id, "upload", NOW, bytes_=100),
            _event(tenant_id, "upload", NOW, bytes_=50),
        ])
        await db_session.commit()

        usage = await get_month_usage(db_session, tenant_id, now=NOW)
        assert usage["queries"] == 2
        assert usage["uploads"] == 2
        assert usage["bytes"] == 150

    async def test_is_tenant_scoped(self, db_session, tenants):
        tenant_a, tenant_b = tenants
        db_session.add_all([
            _event(tenant_a, "query", NOW),
            _event(tenant_b, "query", NOW),
            _event(tenant_b, "query", NOW),
        ])
        await db_session.commit()

        usage_a = await get_month_usage(db_session, tenant_a, now=NOW)
        usage_b = await get_month_usage(db_session, tenant_b, now=NOW)
        assert usage_a["queries"] == 1
        assert usage_b["queries"] == 2

    async def test_excludes_previous_month(self, db_session, tenants):
        tenant_id, _ = tenants
        db_session.add_all([
            _event(tenant_id, "query", datetime(2026, 11, 30, 23, 59, 59, tzinfo=timezone.utc)),
            _event(tenant_id, "query", NOW),
        ])
        await db_session.commit()

        usage = await get_month_usage(db_session, tenant_id, now=NOW)
        assert usage["queries"] == 1

    async def test_includes_first_second_of_month(self, db_session, tenants):
        tenant_id, _ = tenants
        db_session.add(_event(tenant_id, "query", datetime(2026, 12, 1, 0, 0, 0, tzinfo=timezone.utc)))
        await db_session.commit()

        usage = await get_month_usage(db_session, tenant_id, now=NOW)
        assert usage["queries"] == 1

    async def test_injected_now_decides_the_window(self, db_session, tenants):
        tenant_id, _ = tenants
        db_session.add(_event(tenant_id, "query", NOW))
        await db_session.commit()

        usage = await get_month_usage(
            db_session, tenant_id, now=datetime(2027, 1, 5, tzinfo=timezone.utc)
        )
        assert usage["queries"] == 0
        assert usage["period_start"] == datetime(2027, 1, 1, tzinfo=timezone.utc)

class TestCheckQueryQuota:
    async def test_under_quota_returns_used_count(self, db_session, tenants):
        tenant_id, _ = tenants
        db_session.add_all([_event(tenant_id, "query", NOW)])
        await db_session.commit()

        used = await check_query_quota(db_session, tenant_id, quota=10, now=NOW)
        assert used == 1

    async def test_at_quota_raises(self, db_session, tenants):
        tenant_id, _ = tenants
        db_session.add_all([_event(tenant_id, "query", NOW)])
        await db_session.commit()

        with pytest.raises(QuotaExceededError):
            await check_query_quota(db_session, tenant_id, quota=1, now=NOW)

    async def test_only_query_events_count(self, db_session, tenants):
        tenant_id, _ = tenants
        db_session.add_all([_event(tenant_id, "upload", NOW, bytes_=10)])
        await db_session.commit()

        used = await check_query_quota(db_session, tenant_id, quota=10, now=NOW)
        assert used == 0