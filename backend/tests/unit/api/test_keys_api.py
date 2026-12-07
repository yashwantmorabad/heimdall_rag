import pytest
from datetime import datetime, timezone, timedelta
from unittest.mock import patch
from uuid import UUID

from httpx import AsyncClient, ASGITransport

from app.main import app
from app.services.keys import create_api_key

TENANT_A = UUID("11111111-1111-1111-1111-111111111111")
TENANT_B = UUID("22222222-2222-2222-2222-222222222222")


@pytest.fixture
async def client():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


@pytest.fixture
async def admin_headers(db_session):
    "Create tenant A and an admin key; return the header for API calls."
    from app.db.models.tenant import Tenant
    from sqlalchemy.dialects.postgresql import insert as pg_insert
    await db_session.execute(
        pg_insert(Tenant).values(id=TENANT_A, name="keys-api-tenant").on_conflict_do_nothing(index_elements=["id"])
    )
    await db_session.commit()
    _, full_key = await create_api_key(db_session, TENANT_A, "Admin Key", ["admin"])
    return {"X-API-Key": full_key}


def _limit_settings(limit: int):
    "Settings with a chosen key limit, so tests don't depend on your .env."
    from app.core.config import Settings
    s = Settings(
        environment="test",
        database_url="postgresql://test",
        redis_url="redis://test",
        secret_key="test",
    )
    s.max_active_keys_per_tenant = limit
    return s

@pytest.mark.asyncio
async def test_401_missing_key(client):
    r = await client.get("/v1/keys")
    assert r.status_code == 401
    assert r.json()["detail"]["code"] == "unauthorized"


@pytest.mark.asyncio
async def test_403_without_admin_scope(client, db_session, admin_headers):
    _, full_key = await create_api_key(db_session, TENANT_A, "Query Only", ["query"])
    r = await client.get("/v1/keys", headers={"X-API-Key": full_key})
    assert r.status_code == 403
    assert r.json()["detail"]["code"] == "forbidden"


@pytest.mark.asyncio
async def test_create_then_list_never_shows_secret(client, admin_headers):
    r = await client.post(
        "/v1/keys",
        json={"name": "App Key", "scopes": ["query", "documents"]},
        headers=admin_headers,
    )
    assert r.status_code == 201
    data = r.json()
    assert data["key"].startswith("hk_live_")  # secret shown ONCE here
    assert data["name"] == "App Key"
    assert data["scopes"] == ["query", "documents"]

    r2 = await client.get("/v1/keys", headers=admin_headers)
    assert r2.status_code == 200
    assert len(r2.json()["keys"]) == 2
    for item in r2.json()["keys"]:
        # Exactly these fields, nothing more: no "key", no "key_hash"
        assert set(item) == {
            "id", "key_prefix", "name", "scopes",
            "expires_at", "revoked_at", "last_used_at", "created_at",
        }


@pytest.mark.asyncio
async def test_422_unknown_scope(client, admin_headers):
    r = await client.post(
        "/v1/keys", json={"name": "Bad", "scopes": ["superuser"]}, headers=admin_headers
    )
    assert r.status_code == 422
    assert r.json()["detail"]["code"] == "invalid_scopes"


@pytest.mark.asyncio
async def test_422_empty_scopes(client, admin_headers):
    r = await client.post(
        "/v1/keys", json={"name": "Bad", "scopes": []}, headers=admin_headers
    )
    assert r.status_code == 422


@pytest.mark.asyncio
async def test_409_key_limit(client, admin_headers):
    # The admin key already counts as 1 active key; limit 1 means full.
    with patch("app.services.keys.get_settings", return_value=_limit_settings(1)):
        r = await client.post(
            "/v1/keys", json={"name": "One Too Many", "scopes": ["query"]}, headers=admin_headers
        )
    assert r.status_code == 409
    assert r.json()["detail"]["code"] == "key_limit_reached"


@pytest.mark.asyncio
async def test_delete_then_reuse_revoked_key_401(client, admin_headers):
    r = await client.post(
        "/v1/keys", json={"name": "Temp Admin", "scopes": ["admin"]}, headers=admin_headers
    )
    secret, key_id = r.json()["key"], r.json()["id"]

    r_del = await client.delete(f"/v1/keys/{key_id}", headers=admin_headers)
    assert r_del.status_code == 204

    r_use = await client.get("/v1/keys", headers={"X-API-Key": secret})
    assert r_use.status_code == 401
    assert r_use.json()["detail"]["code"] == "unauthorized"

@pytest.mark.asyncio
async def test_expired_key_401(client, db_session, admin_headers):
    past = datetime.now(timezone.utc) - timedelta(days=1)
    _, full_key = await create_api_key(db_session, TENANT_A, "Expired", ["admin"], expires_at=past)
    r = await client.get("/v1/keys", headers={"X-API-Key": full_key})
    assert r.status_code == 401


@pytest.mark.asyncio
async def test_expired_and_revoked_have_same_401_body(client, db_session, admin_headers):
    past = datetime.now(timezone.utc) - timedelta(days=1)
    _, expired_key = await create_api_key(db_session, TENANT_A, "Expired", ["admin"], expires_at=past)
    revoked_row, revoked_key = await create_api_key(db_session, TENANT_A, "Revoked", ["admin"])
    revoked_row.revoked_at = datetime.now(timezone.utc)
    await db_session.commit()

    r_expired = await client.get("/v1/keys", headers={"X-API-Key": expired_key})
    r_revoked = await client.get("/v1/keys", headers={"X-API-Key": revoked_key})
    assert r_expired.status_code == r_revoked.status_code == 401
    assert r_expired.json() == r_revoked.json()


@pytest.mark.asyncio
async def test_delete_foreign_tenant_key_404(client, db_session, admin_headers):
    from app.db.models.tenant import Tenant
    from sqlalchemy.dialects.postgresql import insert as pg_insert
    await db_session.execute(
        pg_insert(Tenant).values(id=TENANT_B, name="tenant-b").on_conflict_do_nothing(index_elements=["id"])
    )
    await db_session.commit()
    b_row, b_secret = await create_api_key(db_session, TENANT_B, "B Key", ["admin"])

    r = await client.delete(f"/v1/keys/{b_row.id}", headers=admin_headers)
    assert r.status_code == 404

    # Tenant B's key must NOT have been revoked: it still authenticates.
    from app.services.keys import authenticate_api_key
    assert await authenticate_api_key(db_session, b_secret) is not None


@pytest.mark.asyncio
async def test_rotate_same_scopes_and_expiry_secret_once(client, admin_headers):
    r = await client.post(
        "/v1/keys",
        json={"name": "App", "scopes": ["query", "documents"], "expires_at": "2027-06-30T00:00:00Z"},
        headers=admin_headers,
    )
    old = r.json()
    r_rot = await client.post(f"/v1/keys/{old['id']}/rotate", headers=admin_headers)
    assert r_rot.status_code == 201
    new = r_rot.json()
    assert new["key"].startswith("hk_live_")
    assert new["key"] != old["key"]
    assert new["scopes"] == old["scopes"]
    assert new["expires_at"] == old["expires_at"]

    # The NEW key authenticates (documents scope); the OLD one is dead.
    assert (await client.get("/v1/documents", headers={"X-API-Key": new["key"]})).status_code == 200
    assert (await client.get("/v1/documents", headers={"X-API-Key": old["key"]})).status_code == 401


@pytest.mark.asyncio
async def test_rotate_at_limit_not_blocked(client, db_session, admin_headers):
    with patch("app.services.keys.get_settings", return_value=_limit_settings(1)):
        # Creating is blocked (1 active admin key, limit 1)...
        r = await client.post(
            "/v1/keys", json={"name": "Nope", "scopes": ["query"]}, headers=admin_headers
        )
        assert r.status_code == 409

        # ...but rotating the admin key itself still works.
        from app.db.models.api_key import ApiKey
        from sqlalchemy import select
        result = await db_session.execute(
            select(ApiKey).where(ApiKey.tenant_id == TENANT_A, ApiKey.name == "Admin Key")
        )
        admin_row = result.scalar_one()
        r_rot = await client.post(f"/v1/keys/{admin_row.id}/rotate", headers=admin_headers)
        assert r_rot.status_code == 201


@pytest.mark.asyncio
async def test_rotate_revoked_key_409(client, admin_headers):
    r = await client.post("/v1/keys", json={"name": "Temp", "scopes": ["admin"]}, headers=admin_headers)
    key_id = r.json()["id"]
    await client.delete(f"/v1/keys/{key_id}", headers=admin_headers)
    r_rot = await client.post(f"/v1/keys/{key_id}/rotate", headers=admin_headers)
    assert r_rot.status_code == 409