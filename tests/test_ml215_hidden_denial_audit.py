"""Regression coverage for concealed medication-access audit outcomes."""

from types import SimpleNamespace
from typing import cast
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from fastapi import Request
from httpx import ASGITransport, AsyncClient

from app.database.session import get_session
from app.main import app
from app.modules.identity.auth import get_current_user
from app.modules.identity.models import User
from app.modules.identity.request_limits import require_authenticated_rate_limit
from app.modules.medication import service as medication_service


class AuditSink:
    """Small async-session substitute that captures the persisted audit event."""

    def __init__(self) -> None:
        self.events = []
        self.committed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return False

    def add(self, event) -> None:
        self.events.append(event)

    async def scalar(self, _statement):
        return None

    async def flush(self) -> None:
        return None

    async def commit(self) -> None:
        self.committed = True


class ConcealedMedicationDenialAuditTests(IsolatedAsyncioTestCase):
    async def test_concealed_medication_404_is_persisted_as_denied(self):
        actor_id = uuid4()
        actor = cast(User, SimpleNamespace(id=actor_id, status="active"))
        audit_sink = AuditSink()

        async def database():
            yield object()

        async def authenticated_user(request: Request) -> User:
            request.state.audit_actor_user_id = actor_id
            return actor

        old_overrides = app.dependency_overrides.copy()
        old_audit_factory = getattr(app.state, "audit_session_factory", None)
        app.dependency_overrides.update(
            {
                get_session: database,
                get_current_user: authenticated_user,
                require_authenticated_rate_limit: lambda: None,
            }
        )
        app.state.audit_session_factory = lambda: audit_sink

        try:
            with patch.object(
                medication_service,
                "list_schedules",
                new=AsyncMock(
                    side_effect=medication_service.ConcealedMedicationAccessDenied()
                ),
            ):
                async with AsyncClient(
                    transport=ASGITransport(app=app),
                    base_url="http://testserver",
                ) as client:
                    response = await client.get(
                        f"/api/v1/patients/{uuid4()}/medication-schedules"
                        "?page=1&page_size=20"
                    )

            self.assertEqual(response.status_code, 404)
            self.assertEqual(response.json()["code"], "RESOURCE_NOT_FOUND")
            self.assertEqual(
                response.json()["request_id"],
                response.headers["x-request-id"],
            )
            self.assertTrue(audit_sink.committed)
            self.assertEqual(len(audit_sink.events), 1)
            self.assertEqual(audit_sink.events[0].action, "api.request")
            self.assertEqual(audit_sink.events[0].outcome, "denied")
        finally:
            app.dependency_overrides.clear()
            app.dependency_overrides.update(old_overrides)
            if old_audit_factory is None:
                del app.state.audit_session_factory
            else:
                app.state.audit_session_factory = old_audit_factory
