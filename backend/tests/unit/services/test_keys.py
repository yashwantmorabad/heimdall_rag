import hashlib
import secrets
from datetime import datetime, timezone, timedelta
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.keys import (
    generate_key,
    verify_key,
    create_api_key,
    authenticate_api_key,
    get_api_key_by_prefix,
    revoke_api_key,
)
from app.db.models.api_key import ApiKey
@pytest.fixture
def mock_session():
    """Mock AsyncSession for unit tests."""
    return MagicMock(spec=AsyncSession)


@pytest.fixture
def sample_key_data():
    """Generate a sample key and its components."""
    full_key, key_prefix, key_hash = generate_key()
    return {
        "full_key": full_key,
        "key_prefix": key_prefix,
        "key_hash": key_hash,
    }

@pytest.fixture
def api_key_row(sample_key_data):
    """Create a mock ApiKey row."""
    return ApiKey(
        id=uuid4(),
        tenant_id=UUID("11111111-1111-1111-1111-111111111111"),
        name="Test Key",
        key_prefix=sample_key_data["key_prefix"],
        key_hash=sample_key_data["key_hash"],
        scopes=["documents", "query"],
        expires_at=None,
        revoked_at=None,
        last_used_at=None,
        created_at=datetime.now(timezone.utc),
    )

class TestGenerateKey:
    """Tests for generate_key()."""

    def test_key_generated_format_hk_live_(self):
        """Generated key starts with 'hk_live_' + 64 hex chars."""
        full_key, key_prefix, key_hash = generate_key()

        assert full_key.startswith("hk_live_")
        # hk_live_ (8 chars) + 64 hex = 72 chars total
        assert len(full_key) == 72
        # After prefix, all hex
        hex_part = full_key[8:]
        assert all(c in "0123456789abcdef" for c in hex_part)

    def test_key_prefix_is_first_24_chars(self):
        """key_prefix is first 24 chars of full key."""
        full_key, key_prefix, key_hash = generate_key()
        assert key_prefix == full_key[:24]

    def test_key_hash_is_sha256_of_full_key(self):
        """key_hash is SHA-256 of full_key, computed independently."""
        full_key, key_prefix, key_hash = generate_key()
        expected_hash = hashlib.sha256(full_key.encode()).hexdigest()
        assert key_hash == expected_hash

    def test_two_generated_keys_differ(self):
        """Two calls produce different keys."""
        key1, _, _ = generate_key()
        key2, _, _ = generate_key()
        assert key1 != key2

    def test_key_has_sufficient_entropy(self):
        """Key uses secrets.token_hex(32) = 256 bits entropy."""
        # Run multiple times, ensure no collisions in small sample
        keys = [generate_key()[0] for _ in range(100)]
        assert len(set(keys)) == 100

class TestVerifyKey:
    """Tests for verify_key()."""

    def test_verify_accepts_valid_key(self, sample_key_data):
        """Correct key matches its hash."""
        assert verify_key(sample_key_data["full_key"], sample_key_data["key_hash"]) is True

    def test_verify_rejects_wrong_key(self, sample_key_data):
        """Wrong key does not match hash."""
        assert verify_key("hk_live_wrongkey12345678901234567890123456789012345678901234", sample_key_data["key_hash"]) is False

    def test_verify_rejects_empty_key(self, sample_key_data):
        """Empty key rejected."""
        assert verify_key("", sample_key_data["key_hash"]) is False

    def test_verify_rejects_none_key(self, sample_key_data):
        """None key rejected."""
        assert verify_key(None, sample_key_data["key_hash"]) is False

    def test_verify_rejects_empty_hash(self):
        """Empty hash rejected."""
        assert verify_key("hk_live_somekey12345678901234567890123456789012345678901234", "") is False

    def test_verify_uses_constant_time_compare(self):
        """
        Guard: verify_key uses secrets.compare_digest (constant-time).
        This test ensures a future change to == is caught.
        """
        # We can't directly test timing, but we verify the implementation uses compare_digest
        import app.services.keys as keys_module
        import inspect
        source = inspect.getsource(keys_module.verify_key)
        assert "compare_digest" in source, "verify_key must use secrets.compare_digest"
        assert "==" not in source or "secrets.compare_digest" in source

class TestAuthenticateApiKeyMocked:
    """Tests for authenticate_api_key() with mocked DB."""

    @pytest.mark.asyncio
    async def test_unknown_prefix_rejected(self, mock_session):
        """Unknown prefix returns None (no leak)."""
        mock_session.execute = AsyncMock(return_value=MagicMock(
            scalar_one_or_none=MagicMock(return_value=None)
        ))
        
        result = await authenticate_api_key(mock_session, "hk_live_unknown12345678901234567890123456789012345678901234")
        assert result is None

    @pytest.mark.asyncio
    async def test_correct_prefix_wrong_key_rejected(self, mock_session, api_key_row, sample_key_data):
        """Correct prefix but wrong key -> rejected, last_used_at NOT updated."""
        # Mock get_api_key_by_prefix to return our key row
        with patch("app.services.keys.get_api_key_by_prefix", return_value=api_key_row):
            # Use a different key with same prefix
            wrong_key = "hk_live_wrongkey12345678901234567890123456789012345678901234"
            result = await authenticate_api_key(mock_session, wrong_key)
            
            assert result is None
            # last_used_at should NOT be updated
            mock_session.commit.assert_not_called()

    @pytest.mark.asyncio
    async def test_correct_key_accepted_updates_last_used_at(self, mock_session, api_key_row, sample_key_data):
        """Correct key -> returns ApiKey, updates last_used_at in database."""
        with patch("app.services.keys.get_api_key_by_prefix", return_value=api_key_row):
            result = await authenticate_api_key(mock_session, sample_key_data["full_key"])
            
            assert result is not None
            assert result.id == api_key_row.id
            # last_used_at is updated in database via SQL, not on in-memory object
            # Verify the update was executed by checking commit was called
            mock_session.commit.assert_called_once()
            # Verify execute was called with an update statement for last_used_at
            execute_calls = mock_session.execute.call_args_list
            assert len(execute_calls) >= 1  # update (get_api_key_by_prefix is mocked)
            # The last call should be the update statement
            update_call = execute_calls[-1]
            assert "update" in str(update_call).lower() or "last_used_at" in str(update_call)

    @pytest.mark.asyncio
    async def test_expired_key_rejected(self, mock_session, api_key_row):
        """Key with expires_at in past -> rejected."""
        api_key_row.expires_at = datetime.now(timezone.utc) - timedelta(hours=1)
        
        with patch("app.services.keys.get_api_key_by_prefix", return_value=api_key_row):
            result = await authenticate_api_key(mock_session, "hk_live_somekey12345678901234567890123456789012345678901234")
            assert result is None

    @pytest.mark.asyncio
    async def test_revoked_key_rejected(self, mock_session, api_key_row):
        """Key with revoked_at set -> rejected."""
        api_key_row.revoked_at = datetime.now(timezone.utc)
        
        with patch("app.services.keys.get_api_key_by_prefix", return_value=api_key_row):
            result = await authenticate_api_key(mock_session, "hk_live_somekey12345678901234567890123456789012345678901234")
            assert result is None

    @pytest.mark.asyncio
    async def test_key_with_no_expiry_works(self, mock_session, api_key_row):
        """Key with expires_at=None works."""
        api_key_row.expires_at = None
        
        with patch("app.services.keys.get_api_key_by_prefix", return_value=api_key_row):
            # Need a valid key - use the one from sample_key_data
            from app.services.keys import generate_key
            full_key, _, key_hash = generate_key()
            api_key_row.key_hash = key_hash
            api_key_row.key_prefix = full_key[:24]
            
            result = await authenticate_api_key(mock_session, full_key)
            assert result is not None

    @pytest.mark.asyncio
    async def test_all_failures_return_same_none(self, mock_session, api_key_row):
        """
        All failure reasons (unknown prefix, wrong key, expired, revoked) 
        return None - no information leakage.
        """
        failure_cases = [
            ("unknown_prefix", "hk_live_unknown12345678901234567890123456789012345678901234", None),
            ("wrong_key", "hk_live_wrongkey12345678901234567890123456789012345678901234", api_key_row),
            ("expired", "hk_live_somekey12345678901234567890123456789012345678901234", api_key_row),
            ("revoked", "hk_live_somekey12345678901234567890123456789012345678901234", api_key_row),
        ]
        
        for name, key, row in failure_cases:
            if row is None:
                mock_session.execute = AsyncMock(return_value=MagicMock(
                    scalar_one_or_none=MagicMock(return_value=None)
                ))
            else:
                if name == "expired":
                    row.expires_at = datetime.now(timezone.utc) - timedelta(hours=1)
                elif name == "revoked":
                    row.revoked_at = datetime.now(timezone.utc)
                else:
                    row.expires_at = None
                    row.revoked_at = None
                
                with patch("app.services.keys.get_api_key_by_prefix", return_value=row):
                    result = await authenticate_api_key(mock_session, key)
                    assert result is None, f"Failure case '{name}' should return None"

class TestKeyServiceIntegration:
    """Integration test using real heimdall_test database."""

    @pytest.mark.asyncio
    async def test_create_authenticate_revoke_cycle(self):
        """
        Full cycle: create key -> authenticate (success) -> revoke in DB -> authenticate (fail).
        Uses real heimdall_test database.
        """
        from tests.conftest import AsyncTestSessionLocal
        from app.db.models.tenant import Tenant
        from sqlalchemy import delete
        from uuid import UUID

        TENANT_ID = UUID("11111111-1111-1111-1111-111111111111")
        
        async with AsyncTestSessionLocal() as session:
            # Ensure tenant exists
            from sqlalchemy.dialects.postgresql import insert as pg_insert
            await session.execute(
                pg_insert(Tenant).values(id=TENANT_ID, name="test-tenant").on_conflict_do_nothing(index_elements=["id"])
            )
            await session.commit()

            # Create key
            api_key, full_key = await create_api_key(
                session, TENANT_ID, "Integration Test Key", ["documents", "query"]
            )
            await session.commit()

            # 1. Authenticate with valid key -> success
            authenticated = await authenticate_api_key(session, full_key)
            assert authenticated is not None
            assert authenticated.id == api_key.id
            assert authenticated.last_used_at is not None

            # 2. Revoke the key in database
            from datetime import datetime, timezone
            from sqlalchemy import update
            from app.db.models.api_key import ApiKey as ApiKeyModel

            await session.execute(
                update(ApiKeyModel)
                .where(ApiKeyModel.id == api_key.id)
                .values(revoked_at=datetime.now(timezone.utc))
            )
            await session.commit()

            # 3. Authenticate again -> must fail (revoked)
            revoked_result = await authenticate_api_key(session, full_key)
            assert revoked_result is None

            # Cleanup
            await session.execute(delete(ApiKeyModel).where(ApiKeyModel.id == api_key.id))
            await session.commit()

TENANT_A = UUID("44444444-4444-4444-4444-444444444444")
TENANT_B = UUID("55555555-5555-5555-5555-555555555555")

def _limit_settings(limit: int):
    from app.core.config import Settings
    s = Settings(
        environment="test",
        database_url="postgresql://test",
        redis_url="redis://test",
        secret_key="test",
    )
    s.max_active_keys_per_tenant = limit
    return s

@pytest_asyncio.fixture
async def two_tenants(db_session):
    from app.db.models.tenant import Tenant
    from sqlalchemy.dialects.postgresql import insert as pg_insert
    await db_session.execute(
        pg_insert(Tenant).values([
            {"id": TENANT_A, "name": "svc-tenant-a"},
            {"id": TENANT_B, "name": "svc-tenant-b"},
        ]).on_conflict_do_nothing(index_elements=["id"])
    )
    await db_session.commit()

class TestKeyServiceDatabase:
    @pytest.mark.asyncio
    async def test_unknown_scope_rejected(self, two_tenants, db_session):
        with pytest.raises(ValueError, match="Unknown scope"):
            await create_api_key(db_session, TENANT_A, "bad", ["query", "superuser"])

    @pytest.mark.asyncio
    async def test_empty_scopes_rejected(self, two_tenants, db_session):
        with pytest.raises(ValueError, match="At least one scope"):
            await create_api_key(db_session, TENANT_A, "bad", [])

    @pytest.mark.asyncio
    async def test_limit_blocks_creation(self, two_tenants, db_session):
        from app.services.keys import KeyLimitError
        with patch("app.services.keys.get_settings", return_value=_limit_settings(2)):
            await create_api_key(db_session, TENANT_A, "k1", ["query"])
            await create_api_key(db_session, TENANT_A, "k2", ["query"])
            with pytest.raises(KeyLimitError):
                await create_api_key(db_session, TENANT_A, "k3", ["query"])

    @pytest.mark.asyncio
    async def test_expired_keys_do_not_count(self, two_tenants, db_session):
        past = datetime.now(timezone.utc) - timedelta(days=1)
        with patch("app.services.keys.get_settings", return_value=_limit_settings(1)):
            await create_api_key(db_session, TENANT_A, "old", ["query"], expires_at=past)
            # Limit is 1; the expired key must not consume the only slot.
            key2, _ = await create_api_key(db_session, TENANT_A, "k2", ["query"])

    @pytest.mark.asyncio
    async def test_revoked_keys_do_not_count(self, two_tenants, db_session):
        with patch("app.services.keys.get_settings", return_value=_limit_settings(1)):
            key1, _ = await create_api_key(db_session, TENANT_A, "k1", ["query"])
            await revoke_api_key(db_session, TENANT_A, key1.id)
            # Limit is 1; the revoked key must not consume the only slot.
            key2, _ = await create_api_key(db_session, TENANT_A, "k2", ["query"])

    @pytest.mark.asyncio
    async def test_list_is_tenant_scoped(self, two_tenants, db_session):
        from app.services.keys import list_api_keys
        await create_api_key(db_session, TENANT_A, "a1", ["query"])
        await create_api_key(db_session, TENANT_B, "b1", ["query"])
        keys = await list_api_keys(db_session, TENANT_A)
        assert len(keys) == 1
        assert keys[0].name == "a1"

    @pytest.mark.asyncio
    async def test_get_by_id_rejects_foreign_tenant(self, two_tenants, db_session):
        from app.services.keys import get_api_key_by_id
        key, _ = await create_api_key(db_session, TENANT_A, "a1", ["query"])
        assert await get_api_key_by_id(db_session, TENANT_B, key.id) is None
        assert await get_api_key_by_id(db_session, TENANT_A, key.id) is not None

    @pytest.mark.asyncio
    async def test_revoke_then_authenticate_fails(self, two_tenants, db_session):
        key, full_key = await create_api_key(db_session, TENANT_A, "a1", ["query"])
        assert await revoke_api_key(db_session, TENANT_B, key.id) is False
        assert await revoke_api_key(db_session, TENANT_A, key.id) is True
        assert await authenticate_api_key(db_session, full_key) is None

    @pytest.mark.asyncio
    async def test_rotate_replaces_and_old_stops_working(self, two_tenants, db_session):
        from app.services.keys import rotate_api_key
        old, full_old = await create_api_key(db_session, TENANT_A, "a1", ["query", "documents"])
        new, full_new = await rotate_api_key(db_session, TENANT_A, old.id)
        assert full_new != full_old
        assert new.scopes == ["query", "documents"]
        assert new.name == "a1"
        assert new.expires_at is None
        await db_session.refresh(old)
        assert old.revoked_at is not None
        assert await authenticate_api_key(db_session, full_old) is None
        assert await authenticate_api_key(db_session, full_new) is not None

    @pytest.mark.asyncio
    async def test_rotate_works_when_tenant_at_limit(self, two_tenants, db_session):
        from app.services.keys import rotate_api_key
        with patch("app.services.keys.get_settings", return_value=_limit_settings(1)):
            old, _ = await create_api_key(db_session, TENANT_A, "a1", ["query"])
            new, _ = await rotate_api_key(db_session, TENANT_A, old.id)
            assert new is not None

    @pytest.mark.asyncio
    async def test_rotate_revoked_key_raises(self, two_tenants, db_session):
        from app.services.keys import rotate_api_key
        old, _ = await create_api_key(db_session, TENANT_A, "a1", ["query"])
        await revoke_api_key(db_session, TENANT_A, old.id)
        with pytest.raises(ValueError, match="Cannot rotate a revoked key"):
            await rotate_api_key(db_session, TENANT_A, old.id)