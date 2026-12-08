"""Pytest fixtures for integration tests (test database only)."""


import sys
from pathlib import Path
from urllib.parse import urlparse

# Ensure backend directory is on sys.path for imports like "app.core.config"
BACKEND_DIR = Path(__file__).parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import pytest
import pytest_asyncio
from sqlalchemy import text, delete
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import get_settings
from app.db.models.api_key import ApiKey
from app.db.models.chunk import Chunk as ChunkModel
from app.db.models.document import Document
from app.db.models.tenant import Tenant
from app.db.models.usage_event import UsageEvent as UsageEventModel

# ──────────────────────────────────────────────────────────────────────────────
# Guard: validate TEST_DATABASE_URL BEFORE any engine is created
# ──────────────────────────────────────────────────────────────────────────────
def validate_test_database_url(url: str|None)-> None:
    """
    Ensure the test database URL points to exactly the 'heimdall_test' database.
    Raises RuntimeError with a clear message if not.
    """
    if not url:
        raise RuntimeError("TEST_DATABASE_URL not set.")
    # Extract database name from postgresql://user:pass@host:port/dbname
    parsed = urlparse(url)
    db_name = parsed.path.lstrip("/")
    if not db_name:
        raise RuntimeError("TEST_DATABASE_URL has no database name.")
    if db_name != "heimdall_test":
        raise RuntimeError(f"Refusing to run tests on database other than 'heimdall_test': {db_name}.")

settings = get_settings()
validate_test_database_url(settings.test_database_url)

# ──────────────────────────────────────────────────────────────────────────────
# Test engine with NullPool (no connection pooling → no event-loop affinity)
# ──────────────────────────────────────────────────────────────────────────────
def _make_test_engine():
    settings = get_settings()
    if not settings.test_database_url:
        raise RuntimeError("TEST_DATABASE_URL not set in .env")
    return create_async_engine(
        settings.test_database_url,
        pool_pre_ping=True,
        poolclass=NullPool,   # <-- key fix: no pooled connections across loops
    )


_test_engine = _make_test_engine()
AsyncTestSessionLocal = async_sessionmaker(_test_engine, expire_on_commit=False)


# ──────────────────────────────────────────────────────────────────────────────
# Per-test session fixture with automatic cleanup
# ──────────────────────────────────────────────────────────────────────────────
@pytest_asyncio.fixture
async def db_session() -> AsyncSession:
    """Provide a clean test DB session. Truncates test tables before each test."""
    # Cleanup FIRST: truncate test tables in correct FK order (children first)
    async with AsyncTestSessionLocal() as session:
        await session.execute(delete(ChunkModel))
        await session.execute(delete(Document))
        await session.execute(delete(UsageEventModel))
        await session.execute(delete(ApiKey))
        await session.execute(delete(Tenant))
        await session.commit()

    async with AsyncTestSessionLocal() as session:
        yield session

    # Also cleanup after test for safety
    async with AsyncTestSessionLocal() as session:
        await session.execute(delete(ChunkModel))
        await session.execute(delete(Document))
        await session.execute(delete(UsageEventModel))
        await session.execute(delete(ApiKey))
        await session.execute(delete(Tenant))
        await session.commit()


# ──────────────────────────────────────────────────────────────────────────────
# Override FastAPI get_session dependency to use test database
# ──────────────────────────────────────────────────────────────────────────────
@pytest_asyncio.fixture(autouse=True)
async def override_get_session(db_session: AsyncSession):
    """Override get_session to use test database for all tests."""
    from app.main import app
    from app.db.session import get_session as original_get_session
    
    async def _get_test_session():
        yield db_session
    
    app.dependency_overrides[original_get_session] = _get_test_session
    yield
    app.dependency_overrides.clear()


# ──────────────────────────────────────────────────────────────────────────────
# Backward-compat export (if any test imports AsyncTestSessionLocal directly)
# ──────────────────────────────────────────────────────────────────────────────
__all__ = ["AsyncTestSessionLocal", "db_session", "override_get_session"]
