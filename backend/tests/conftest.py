"""Pytest fixtures for integration tests (test database only)."""


import os
import sys
import tempfile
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
from app.db.models.feedback import Feedback
from app.db.models.span import Span
from app.db.models.tenant import Tenant
from app.db.models.trace import Trace
from app.db.models.usage_event import UsageEvent as UsageEventModel
from redis.exceptions import RedisError
class FakeRedis:
    """Minimal in-memory Redis client (INCR/EXPIRE) so tests do not need Redis."""

    def __init__(self):
        self.counters: dict[str, int] = {}
        self.ttls: dict[str, int] = {}
        self.available = True

    async def incr(self, key: str) -> int:
        if not self.available:
            raise RedisError("Redis unavailable")
        self.counters[key] = self.counters.get(key, 0) + 1
        return self.counters[key]

    async def expire(self, key: str, ttl: int) -> bool:
        self.ttls[key] = ttl
        return True
    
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
# One pytest session per database
# ──────────────────────────────────────────────────────────────────────────────
# The db_session fixture wipes every row before/after each test, so two pytest
# sessions on the same database delete each other's tenants (FK violations).
# The OS lock is released automatically when the process exits, so a crashed
# run never leaves a stale lock behind.
@pytest.fixture(scope="session", autouse=True)
def _single_test_session():
    lock_path = Path(tempfile.gettempdir()) / "heimdall_test_suite.lock"
    handle = open(lock_path, "a+b")
    handle.seek(0)
    handle.write(b"\0")
    handle.flush()
    handle.seek(0)
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        pytest.exit(
            "Another pytest session is already using heimdall_test. "
            "Wait for it to finish before starting this one.",
            returncode=1,
        )
    yield
    handle.close()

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
        await session.execute(delete(Feedback))
        await session.execute(delete(Span))
        await session.execute(delete(Trace))
        await session.execute(delete(ApiKey))
        await session.execute(delete(Tenant))
        await session.commit()

    async with AsyncTestSessionLocal() as session:
        yield session

    # Also cleanup after test for safety
        await session.execute(delete(ChunkModel))
        await session.execute(delete(Document))
        await session.execute(delete(UsageEventModel))
        await session.execute(delete(Feedback))
        await session.execute(delete(Span))
        await session.execute(delete(Trace))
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
    # The rate limiter reads app.state.redis; a fresh fake per test keeps the
    # counters (and the limits) isolated.
    app.state.redis = FakeRedis()
    yield
    app.dependency_overrides.clear()
    app.state.redis = None


# ──────────────────────────────────────────────────────────────────────────────
# Backward-compat export (if any test imports AsyncTestSessionLocal directly)
# ──────────────────────────────────────────────────────────────────────────────
__all__ = ["AsyncTestSessionLocal", "db_session", "override_get_session"]
