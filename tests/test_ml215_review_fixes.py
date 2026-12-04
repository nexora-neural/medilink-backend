"""Regression coverage for PR #106 review feedback that needs no database."""

from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from httpx import ASGITransport, AsyncClient

from app.main import app
from app.modules.audit.service import RequestAuditUnavailable


class AuditOutageCorsTests(IsolatedAsyncioTestCase):
    async def test_preflight_is_audited_and_has_request_id(self):
        audit = AsyncMock()
        with patch("app.main.record_api_request", audit):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                response = await client.options(
                    "/api/v1/patients/123/vaccinations",
                    headers={
                        "Origin": "http://localhost:4200",
                        "Access-Control-Request-Method": "POST",
                    },
                )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["access-control-allow-origin"], "http://localhost:4200")
        self.assertTrue(response.headers["x-request-id"])
        audit.assert_awaited_once()
        self.assertEqual(audit.await_args.args[0].method, "OPTIONS")

    async def test_preflight_audit_outage_keeps_cors_and_request_id(self):
        with patch(
            "app.main.record_api_request", new=AsyncMock(side_effect=RequestAuditUnavailable)
        ):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                response = await client.options(
                    "/api/v1/patients/123/vaccinations",
                    headers={
                        "Origin": "http://localhost:4200",
                        "Access-Control-Request-Method": "POST",
                    },
                )
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["code"], "AUDIT_UNAVAILABLE")
        self.assertTrue(response.headers["x-request-id"])
        self.assertEqual(response.headers["access-control-allow-origin"], "http://localhost:4200")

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
