from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from httpx import ASGITransport, AsyncClient

from app.main import app
from tests.fixtures import synthetic_database_check


class HealthApiTests(IsolatedAsyncioTestCase):

    async def request(self, path: str):
        transport = ASGITransport(
            app=app,
            raise_app_exceptions=True,
        )

        async with AsyncClient(
            transport=transport,
            base_url="http://testserver",
        ) as client:
            return await client.get(path)

    async def test_api_health_returns_success(self):
        response = await self.request("/health")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "ok"})

    async def test_database_health_uses_synthetic_success_fixture(self):
        synthetic_check = synthetic_database_check()

        with (
            patch("app.api.router.check_database_connection", synthetic_check),
            patch("app.main.record_api_request") as audit_request,
        ):
            response = await self.request("/api/v1/health/database")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"database": "ok"})
        synthetic_check.assert_awaited_once_with()
        audit_request.assert_awaited_once()

    async def test_database_health_returns_success_and_records_audit(self):
        synthetic_check = synthetic_database_check()

        with (
            patch(
                "app.api.router.check_database_connection",
                synthetic_check,
            ),
            patch(
                "app.main.record_api_request",
            ) as audit_request,
        ):
            response = await self.request(
                "/api/v1/health/database"
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"database": "ok"})
        synthetic_check.assert_awaited_once_with()
        audit_request.assert_awaited_once()