import io
import json
import logging

import pytest
from httpx import AsyncClient, ASGITransport

from app.core.logging import JsonFormatter, request_id_var
from app.main import app


@pytest.fixture
async def client():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c
        
class TestJsonFormatter:
    def test_formats_record_as_json_with_safe_fields(self):
        token = request_id_var.set("req-123")
        try:
            record = logging.LogRecord(
                name="heimdall.test",
                level=logging.INFO,
                pathname=__file__,
                lineno=1,
                msg="hello",
                args=None,
                exc_info=None,
            )
            formatted = JsonFormatter().format(record)
        finally:
            request_id_var.reset(token)

        payload = json.loads(formatted)
        assert payload["level"] == "info"
        assert payload["message"] == "hello"
        assert payload["request_id"] == "req-123"
        assert payload["trace_id"] is None
        assert payload["tenant_id"] is None

class TestRequestLoggingMiddleware:
    @pytest.mark.asyncio
    async def test_does_not_log_headers_or_body(self, client):
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        handler.setFormatter(JsonFormatter())

        logger = logging.getLogger("heimdall")
        original_handlers = logger.handlers
        original_level = logger.level
        logger.handlers = [handler]
        logger.setLevel(logging.INFO)

        try:
            response = await client.post(
                "/v1/query",
                json={"question": "secret question"},
                headers={"X-API-Key": "hk_live_secret"},
            )
        finally:
            logger.handlers = original_handlers
            logger.setLevel(original_level)

        assert response.status_code == 401

        records = [
            json.loads(line)
            for line in stream.getvalue().splitlines()
            if line.strip()
        ]

        assert any(record["path"] == "/v1/query" for record in records)
        assert any(record["status_code"] == 401 for record in records)
        assert all("headers" not in record for record in records)
        assert all("body" not in record for record in records)
        assert all("hk_live_secret" not in json.dumps(record) for record in records)
        assert all("secret question" not in json.dumps(record) for record in records)