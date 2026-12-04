"""Regression coverage for PR #106 review feedback that needs no database."""

from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from httpx import ASGITransport, AsyncClient

from app.main import app
from app.modules.audit.service import RequestAuditUnavailable


class AuditOutageCorsTests(IsolatedAsyncioTestCase):
    async def test_audit_unavailable_response_keeps_cors_and_request_id(self):
        with patch(
            "app.main.record_api_request",
            new=AsyncMock(side_effect=RequestAuditUnavailable),
        ):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                response = await client.get("/health", headers={"Origin": "http://localhost:4200"})

        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["code"], "AUDIT_UNAVAILABLE")
        self.assertTrue(response.headers.get("x-request-id"))
        self.assertEqual(
            response.headers.get("access-control-allow-origin"), "http://localhost:4200"
        )
        self.assertIn(
            "x-request-id",
            response.headers.get("access-control-expose-headers", "").lower(),
        )
