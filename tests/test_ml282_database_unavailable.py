from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from httpx import ASGITransport, AsyncClient
from sqlalchemy.exc import IntegrityError, OperationalError

from app.database.session import get_session, is_database_unavailable
from app.main import app
from app.modules.audit.service import RequestAuditUnavailable
from app.modules.identity.auth import get_current_user
from app.modules.identity.request_limits import require_upload_rate_limit


def db_failure():
    return OperationalError(
        None, None, ConnectionResetError("private connection details"), connection_invalidated=True
    )


class DatabaseUnavailableTests(IsolatedAsyncioTestCase):
    async def test_health_outage_keeps_service_unavailable_when_audit_also_fails(self):
        with (
            patch("app.api.router.check_database_connection", AsyncMock(side_effect=db_failure())),
            patch("app.main.record_api_request", AsyncMock(side_effect=RequestAuditUnavailable())),
        ):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                response = await client.get("/api/v1/health/database")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["code"], "SERVICE_UNAVAILABLE")
        self.assertEqual(response.json()["request_id"], response.headers["x-request-id"])
        self.assertNotIn("private connection details", response.text)
        self.assertEqual(response.headers["cache-control"], "no-store")

    async def test_upload_database_failure_returns_503(self):
        app.dependency_overrides[get_session] = lambda: object()
        app.dependency_overrides[get_current_user] = lambda: object()
        app.dependency_overrides[require_upload_rate_limit] = lambda: None
        try:
            with (
                patch(
                    "app.modules.documents.router._validate",
                    AsyncMock(return_value="application/pdf"),
                ),
                patch(
                    "app.modules.documents.service.upload_document",
                    AsyncMock(side_effect=db_failure()),
                ),
                patch("app.main.record_api_request", AsyncMock()),
            ):
                async with AsyncClient(
                    transport=ASGITransport(app=app), base_url="http://test"
                ) as client:
                    response = await client.post(
                        f"/api/v1/patients/{uuid4()}/documents",
                        data={"document_type": "report"},
                        files={"file": ("test.pdf", b"test", "application/pdf")},
                    )
            self.assertEqual(response.status_code, 503)
            self.assertEqual(response.json()["code"], "SERVICE_UNAVAILABLE")
            self.assertEqual(response.json()["request_id"], response.headers["x-request-id"])
        finally:
            app.dependency_overrides.clear()

    def test_integrity_and_storage_errors_are_not_database_outages(self):
        self.assertFalse(
            is_database_unavailable(IntegrityError(None, None, Exception("constraint")))
        )
        self.assertFalse(is_database_unavailable(OSError("storage failure")))
