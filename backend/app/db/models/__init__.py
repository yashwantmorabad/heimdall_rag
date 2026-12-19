"""Import every model here so Alembic and the app see all tables on Base.metadata."""

from app.db.models.api_key import ApiKey
from app.db.models.chunk import Chunk
from app.db.models.document import Document
from app.db.models.feedback import Feedback
from app.db.models.span import Span
from app.db.models.trace import Trace
from app.db.models.tenant import Tenant
from app.db.models.user import User
from app.db.models.user import User
from app.db.models.usage_event import UsageEvent

__all__ = [
    "ApiKey",
    "Chunk",
    "Document",
    "Feedback",
    "Span",
    "Tenant",
    "Trace",
    "User",
]
