"""Synthetic integration-client workflow through the actual application middleware."""

import hashlib
import os
from datetime import UTC, date, datetime, timedelta
from io import BytesIO
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, skipUnless
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

from httpx import ASGITransport, AsyncClient
from pypdf import PdfWriter
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database.session import get_session
from app.main import app
from app.modules.audit.models import AuditEvent
from app.modules.identity.auth import AuthenticationError
from app.modules.identity.models import User
from app.modules.integrations.auth import get_active_integration_client
from app.modules.integrations.models import IntegrationClient, IntegrationSubmission
from app.modules.laboratory.models import LabUploadRequest, Report
from app.modules.organizations.models import Organization
from app.modules.profiles.models import PatientProfile

URL = os.getenv("ML215_TEST_DATABASE_URL")


class IntegrationClientAuthorizationUnitTests(IsolatedAsyncioTestCase):
    async def test_client_missing_supported_scope_is_rejected(self):
        client = IntegrationClient(
            id=uuid4(),
            status="active",
            expires_at=datetime.now(UTC) + timedelta(days=1),
            scopes=[],
        )
        database = SimpleNamespace(scalar=AsyncMock(return_value=client))
        request = SimpleNamespace(state=SimpleNamespace(request_id="ml215-scope-check"))

        with self.assertRaises(AuthenticationError) as raised:
            await get_active_integration_client(request, "synthetic-client-key", database)

        self.assertEqual(raised.exception.status_code, 401)
        self.assertFalse(hasattr(request.state, "audit_actor_client_id"))


@skipUnless(URL, "Set ML215_TEST_DATABASE_URL to a migrated disposable database")
class ClientAuditPostgresTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine(URL, hide_parameters=True)
        self.addAsyncCleanup(self.engine.dispose)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)

    async def test_client_replay_and_auth_denials_through_request_audit(self):
        patient_id, admin_id, lab_id, client_id, expired_client_id = (
            uuid4() for _ in range(5)
        )
        credential = f"synthetic-client-{uuid4()}"
        expired_credential = f"synthetic-expired-client-{uuid4()}"
        invalid_credential = f"synthetic-invalid-client-{uuid4()}"
        token = f"synthetic-request-{uuid4()}"
        async with self.sessions() as session:
            session.add_all(
                [
                    User(
                        id=patient_id,
                        firebase_uid=f"ml215-{uuid4()}",
                        display_name="Synthetic patient",
                        status="active",
                    ),
                    User(
                        id=admin_id,
                        firebase_uid=f"ml215-{uuid4()}",
                        display_name="Synthetic admin",
                        status="active",
                    ),
                    Organization(
                        id=lab_id,
                        name=f"Synthetic lab {uuid4()}",
                        type="laboratory",
                        status="active",
                    ),
                ]
            )
            await session.flush()
            session.add_all(
                [
                    PatientProfile(
                        user_id=patient_id, date_of_birth=date(1990, 1, 1), sex="female"
                    ),
                    IntegrationClient(
                        id=client_id,
                        organization_id=lab_id,
                        name="Synthetic client",
                        credential_hash=hashlib.sha256(credential.encode()).hexdigest(),
                        scopes=["reports:write"],
                        status="active",
                        expires_at=datetime.now(UTC) + timedelta(days=1),
                        created_by=admin_id,
                    ),
                    IntegrationClient(
                        id=expired_client_id,
                        organization_id=lab_id,
                        name="Synthetic expired client",
                        credential_hash=hashlib.sha256(expired_credential.encode()).hexdigest(),
                        scopes=["reports:write"],
                        status="active",
                        expires_at=datetime.now(UTC) - timedelta(seconds=1),
                        created_by=admin_id,
                    ),
                ]
            )
            await session.flush()
            session.add(
                LabUploadRequest(
                    patient_user_id=patient_id,
                    laboratory_id=lab_id,
                    request_token_hash=hashlib.sha256(token.encode()).hexdigest(),
                    status="active",
                    expires_at=datetime.now(UTC) + timedelta(days=1),
                )
            )
            await session.commit()

        async def database():
            async with self.sessions() as session:
                yield session

        async def save(upload):
            content = await upload.read()
            return uuid4().hex, len(content), hashlib.sha256(content).hexdigest()

        pdf = PdfWriter()
        pdf.add_blank_page(width=72, height=72)
        stream = BytesIO()
        pdf.write(stream)
        data = {
            "request_token": token,
            "external_report_id": f"ml215-{uuid4()}",
            "lab_reference": f"ml215-{uuid4()}",
            "report_type": "Synthetic report",
        }
        headers = {"Idempotency-Key": "ml215-synthetic-retry", "X-API-Key": credential}
        storage_save = AsyncMock(side_effect=save)
        previous = getattr(app.state, "audit_session_factory", None)
        app.state.audit_session_factory = self.sessions
        try:
            with (
                patch.dict(app.dependency_overrides, {get_session: database}),
                patch(
                    "app.modules.integrations.auth.require_integration_rate_limit", new=AsyncMock()
                ),
                patch(
                    "app.modules.integrations.report_service.storage.save",
                    new=storage_save,
                ),
                patch("app.modules.integrations.report_service.storage.delete", new=AsyncMock()),
            ):
                async with AsyncClient(
                    transport=ASGITransport(app=app), base_url="http://test"
                ) as http:

                    async def submit():
                        return await http.post(
                            "/api/v1/integrations/reports",
                            data=data,
                            files={"file": ("synthetic.pdf", stream.getvalue(), "application/pdf")},
                            headers=headers,
                        )

                    async def submit_with_credential(value):
                        return await http.post(
                            "/api/v1/integrations/reports",
                            data=data,
                            files={
                                "file": (
                                    "synthetic.pdf",
                                    stream.getvalue(),
                                    "application/pdf",
                                )
                            },
                            headers={
                                "Idempotency-Key": "ml215-synthetic-retry",
                                "X-API-Key": value,
                            },
                        )

                    first, replay = await submit(), await submit()
                    self.assertEqual(first.status_code, 201, first.text)
                    self.assertEqual(replay.status_code, 201, replay.text)
                    self.assertEqual(first.json(), replay.json())
                    async with self.sessions() as session:
                        original_report_id = await session.scalar(
                            select(IntegrationSubmission.report_id).where(
                                IntegrationSubmission.id == UUID(first.json()["id"])
                            )
                        )
                    correction = await http.post(
                        f"/api/v1/integrations/reports/{original_report_id}/versions",
                        data={
                            **data,
                            "external_report_id": f"ml215-{uuid4()}",
                            "reason": "Synthetic report correction",
                        },
                        files={
                            "file": (
                                "synthetic-correction.pdf",
                                stream.getvalue(),
                                "application/pdf",
                            )
                        },
                        headers={
                            "Idempotency-Key": "ml215-synthetic-correction",
                            "X-API-Key": credential,
                        },
                    )
                    self.assertEqual(correction.status_code, 201, correction.text)
                    expired = await submit_with_credential(expired_credential)
                    async with self.sessions() as session:
                        client = await session.get(IntegrationClient, client_id)
                        client.status, client.revoked_at = "revoked", datetime.now(UTC)
                        await session.commit()
                    revoked = await submit()
                    invalid = await submit_with_credential(invalid_credential)
                    for response in (expired, revoked, invalid):
                        self.assertEqual(response.status_code, 401, response.text)
                    async with self.sessions() as session:
                        count = await session.scalar(
                            select(func.count())
                            .select_from(IntegrationSubmission)
                            .where(IntegrationSubmission.client_id == client_id)
                        )
                        self.assertEqual(count, 2)
                        original_report = await session.get(Report, original_report_id)
                        self.assertEqual(original_report.status, "superseded")
                        corrected_report_id = await session.scalar(
                            select(IntegrationSubmission.report_id).where(
                                IntegrationSubmission.id == UUID(correction.json()["id"])
                            )
                        )
                        corrected_report = await session.get(Report, corrected_report_id)
                        self.assertEqual(corrected_report.status, "active")
                        self.assertEqual(corrected_report.supersedes_id, original_report_id)
                        business_events = list(
                            (
                                await session.scalars(
                                    select(AuditEvent).where(
                                        AuditEvent.actor_client_id == client_id,
                                        AuditEvent.action.in_(
                                            [
                                                "integration.report_submitted",
                                                "integration.report_replayed",
                                            ]
                                        ),
                                    )
                                )
                            ).all()
                        )
                        self.assertCountEqual(
                            [event.action for event in business_events],
                            [
                                "integration.report_submitted",
                                "integration.report_replayed",
                                "integration.report_submitted",
                            ],
                        )
                        for response, outcome, expected_actor in (
                            (first, "success", client_id),
                            (replay, "success", client_id),
                            (correction, "success", client_id),
                            (expired, "denied", None),
                            (revoked, "denied", None),
                            (invalid, "denied", None),
                        ):
                            event = await session.scalar(
                                select(AuditEvent).where(
                                    AuditEvent.request_id == response.headers["x-request-id"],
                                    AuditEvent.action == "api.request",
                                )
                            )
                            self.assertIsNotNone(event)
                            self.assertEqual(event.outcome, outcome)
                            self.assertEqual(event.actor_client_id, expected_actor)
                            self.assertNotIn(credential, str(event.metadata_))
                            self.assertNotIn(expired_credential, str(event.metadata_))
                            self.assertNotIn(invalid_credential, str(event.metadata_))
                            self.assertNotIn(token, str(event.metadata_))
                        correction_event = await session.scalar(
                            select(AuditEvent).where(
                                AuditEvent.request_id == correction.headers["x-request-id"],
                                AuditEvent.action == "integration.report_submitted",
                            )
                        )
                        self.assertIsNotNone(correction_event)
                        self.assertEqual(correction_event.actor_client_id, client_id)
                        self.assertEqual(storage_save.await_count, 2)
                        original_id = UUID(first.json()["id"])
                        self.assertEqual(original_id, UUID(replay.json()["id"]))
        finally:
            if previous is None:
                del app.state.audit_session_factory
            else:
                app.state.audit_session_factory = previous
