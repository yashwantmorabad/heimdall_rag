from datetime import datetime
from pydantic import BaseModel, Field

class KeyCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)
    scopes: list[str] = Field(..., min_length=1)
    expires_at: datetime | None = None
    
