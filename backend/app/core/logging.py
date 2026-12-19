import logging
import sys
import json
from contextvars import ContextVar
from datetime import datetime, timezone
from typing import Any
from xml.sax import handler

from fastapi import logger

request_id_var: ContextVar[str | None] = ContextVar("request_id", default=None)
trace_id_var: ContextVar[str | None] = ContextVar("trace_id", default=None)
tenant_id_var: ContextVar[str | None] = ContextVar("tenant_id", default=None)

_LOG_RECORD_FIELDS = {
    "name",
    "msg",
    "args",
    "levelname",
    "levelno",
    "pathname",
    "filename",
    "module",
    "exc_info",
    "exc_text",
    "stack_info",
    "lineno",
    "funcName",
    "created",
    "msecs",
    "relativeCreated",
    "thread",
    "threadName",
    "processName",
    "process",
    "taskName",
}
class JsonFormatter(logging.Formatter):

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, timezone.utc).isoformat(),
            "level": record.levelname.lower(),
            "logger": record.name,
            "message": record.getMessage(),
            "request_id": request_id_var.get(),
            "trace_id": trace_id_var.get(),
            "tenant_id": tenant_id_var.get(),
        }

        for key, value in record.__dict__.items():
            if key not in _LOG_RECORD_FIELDS and not key.startswith("_"):
                payload[key] = value

        if record.exc_info and record.exc_info[0]:
            payload["error_type"] = record.exc_info[0].__name__

        return json.dumps(payload, default=str, separators=(",", ":"),ensure_ascii=False)

def get_logger(name: str) -> logging.Logger:
    """Get a Heimdall child logger."""
    return logging.getLogger(name)


def configure_logging() -> None:
    """Attach one JSON handler to the Heimdall logger."""
    logger = logging.getLogger("heimdall")
    logger.handlers.clear()

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    logger.addHandler(handler)

    logger.setLevel(logging.INFO)
    logger.propagate = False