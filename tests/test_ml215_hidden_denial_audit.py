"""Concealed ownership denials set internal request-audit context safely."""

import os
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, skipUnless
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from fastapi import Depends, HTTPException, Request
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database.session import RequestAuditAsyncSession, get_session
from app.main import app
from app.modules.clinical_records import service as clinical_service
from app.modules.consent import service as consent_service
from app.modules.consultations import service as consultation_service
from app.modules.audit.models import AuditEvent
from app.modules.identity.auth import AuthenticationError, get_current_user
from app.modules.identity.models import Role, User, UserRole
from app.modules.identity.request_limits import require_authenticated_rate_limit
from app.modules.medication import service as medication_service
from app.modules.notifications import service as notification_service
from app.modules.operations import service as operations_service
from app.modules.prescriptions import lifecycle, ocr_service, template_service
from app.modules.profiles.models import ProfessionalProfile

ML215_TEST_DATABASE_URL = os.getenv("ML215_TEST_DATABASE_URL")


class AuditSink:
    def __init__(self):
        self.events = []
        self.committed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return False

    def add(self, event):
        self.events.append(event)

    async def flush(self):
        return None

    async def scalar(self, statement):
        return None

    async def commit(self):
        self.committed = True


class ConcealedDenialAuditContextTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.request = SimpleNamespace(state=SimpleNamespace(request_id="ml215-synthetic-request"))

    async def test_foreign_consultation_grant_is_still_404_and_identified_as_concealed(self):
        doctor_id = uuid4()
        grant_id = uuid4()
        db = AsyncMock()
        db.get.return_value = SimpleNamespace(professional_user_id=uuid4())
        with (
            patch.object(consultation_service, "require_verified_professional", AsyncMock()),
            patch.object(
                consultation_service.repository, "lock_doctor_grant", AsyncMock(return_value=None)
            ),
            self.assertRaises(consultation_service.ConcealedConsultationAccessDenied) as raised,
        ):
            await consultation_service.start_consultation(
                db,
                SimpleNamespace(id=doctor_id, status="active"),
                consultation_service.ConsultationInput(grant_id=grant_id),
                self.request.state.request_id,
            )
        self.assertEqual(raised.exception.status_code, 404)

    async def test_foreign_access_grant_revoke_is_concealed(self):
        actor = SimpleNamespace(id=uuid4(), status="active")
        db = AsyncMock()
        db.get.return_value = SimpleNamespace(patient_user_id=uuid4())
        with (
            patch.object(consent_service, "require_patient", AsyncMock()),
            patch.object(
                consent_service.repository, "lock_owned_grant", AsyncMock(return_value=None)
            ),
            self.assertRaises(consent_service.ConcealedGrantAccessDenied) as raised,
        ):
            await consent_service.revoke_grant(db, actor, uuid4(), "synthetic", "req")
        self.assertEqual(raised.exception.status_code, 404)

    async def test_foreign_notification_sets_denial_flag_without_changing_404(self):
        actor = SimpleNamespace(id=uuid4(), status="active")
        session = AsyncMock()
        session.get.return_value = SimpleNamespace(user_id=uuid4())
        with (
            patch.object(
                notification_service.repository,
                "mark_unread_owned",
                AsyncMock(return_value=None),
            ),
            patch.object(
                notification_service.repository, "get_owned", AsyncMock(return_value=None)
            ),
            self.assertRaises(notification_service.NotificationError) as raised,
        ):
            await notification_service.mark_notification_read(
                session, actor, uuid4(), self.request.state.request_id
            )
        self.assertEqual(raised.exception.status, 404)
        self.assertTrue(raised.exception.access_denied)
        session.rollback.assert_awaited_once()

    async def test_foreign_patient_activity_sets_denial_flag(self):
        actor = SimpleNamespace(id=uuid4(), status="active")
        with (
            patch.object(operations_service, "require_role", AsyncMock()),
            self.assertRaises(HTTPException) as raised,
        ):
            await operations_service.activity(
                AsyncMock(), actor, uuid4(), 1, 20, request=self.request
            )
        self.assertEqual(raised.exception.status_code, 404)
        self.assertTrue(self.request.state.audit_access_denied)

    async def test_foreign_medication_item_is_concealed_and_marked(self):
        actor = SimpleNamespace(id=uuid4(), status="active")
        with (
            patch.object(medication_service, "patient_actor", AsyncMock()),
            patch.object(
                medication_service.repository, "lock_item_context", AsyncMock(return_value=None)
            ),
            patch.object(
                medication_service.repository,
                "get_prescription_item_patient_id",
                AsyncMock(return_value=uuid4()),
            ),
            self.assertRaises(medication_service.ConcealedMedicationAccessDenied) as raised,
        ):
            await medication_service.create_schedule(
                AsyncMock(),
                actor,
                actor.id,
                SimpleNamespace(prescription_item_id=uuid4()),
                "request",
            )
        self.assertEqual(raised.exception.status, 404)

    async def test_wrong_consultation_organization_is_concealed(self):
        actor_id, patient_id = uuid4(), uuid4()
        record_id, original_org, current_org = uuid4(), uuid4(), uuid4()
        original_row = SimpleNamespace(id=record_id, recorded_by=actor_id, source="doctor")
        original = {
            "patient_user_id": patient_id,
            "recorded_by": actor_id,
            "source": "doctor",
            "organization_id": original_org,
        }
        with (
            patch.object(
                clinical_service.repository,
                "lock_record",
                AsyncMock(return_value=original_row),
            ),
            patch.object(
                clinical_service.repository, "find_record", AsyncMock(return_value=original)
            ),
            patch.object(
                clinical_service, "access", AsyncMock(return_value=("doctor", current_org))
            ),
            self.assertRaises(clinical_service.ConcealedAccessDenied) as raised,
        ):
            await clinical_service.create_version(
                AsyncMock(),
                SimpleNamespace(id=actor_id),
                record_id,
                SimpleNamespace(),
                "idempotency-key",
                "request",
                {},
            )
        self.assertEqual(raised.exception.status_code, 404)

    async def test_foreign_ocr_patient_is_concealed_and_marked(self):
        with self.assertRaises(AuthenticationError) as raised:
            await ocr_service._require_own_patient(
                AsyncMock(),
                user=SimpleNamespace(id=uuid4(), status="active"),
                request=self.request,
                patient_id=uuid4(),
            )
        self.assertEqual(raised.exception.status_code, 404)
        self.assertTrue(self.request.state.audit_access_denied)

    async def test_foreign_template_is_concealed_and_marked(self):
        owner_id = uuid4()
        with (
            patch.object(
                template_service.repository, "lock_owned_template", AsyncMock(return_value=None)
            ),
            patch.object(
                template_service.repository, "get_template_owner", AsyncMock(return_value=owner_id)
            ),
            self.assertRaises(AuthenticationError) as raised,
        ):
            await template_service.require_owned_template(
                AsyncMock(), SimpleNamespace(id=uuid4()), self.request, uuid4()
            )
        self.assertEqual(raised.exception.status_code, 404)
        self.assertTrue(self.request.state.audit_access_denied)

    async def test_foreign_prescription_lifecycle_is_concealed_and_marked(self):
        actor = SimpleNamespace(id=uuid4(), status="active")
        prescription = SimpleNamespace(patient_user_id=uuid4(), prescriber_user_id=uuid4())
        denied = AuthenticationError(status_code=403, detail="Permission denied.")
        with (
            patch.object(
                lifecycle, "require_prescription_access", AsyncMock(side_effect=denied)
            ),
            self.assertRaises(AuthenticationError) as raised,
        ):
            await lifecycle.authorize(AsyncMock(), actor, self.request, prescription)
        self.assertEqual(raised.exception.status_code, 404)
        self.assertTrue(self.request.state.audit_access_denied)

    async def test_route_handlers_persist_concealed_404_as_denied(self):
        actor = SimpleNamespace(id=uuid4(), status="active")
        audit_sink = AuditSink()

        async def database():
            yield object()

        async def authenticated_user(request: Request):
            request.state.audit_actor_user_id = actor.id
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
        attempts = (
            (
                "/api/v1/consultations",
                {"grant_id": str(uuid4())},
                patch.object(
                    consultation_service,
                    "start_consultation",
                    new=AsyncMock(
                        side_effect=consultation_service.ConcealedConsultationAccessDenied(
                            "Access grant was not found."
                        )
                    ),
                ),
            ),
            (
                f"/api/v1/access-grants/{uuid4()}/revoke",
                {"reason": "Synthetic revocation"},
                patch.object(
                    consent_service,
                    "revoke_grant",
                    new=AsyncMock(side_effect=consent_service.ConcealedGrantAccessDenied()),
                ),
            ),
            (
                f"/api/v1/notifications/{uuid4()}/read",
                None,
                patch.object(
                    notification_service,
                    "mark_notification_read",
                    new=AsyncMock(
                        side_effect=notification_service.NotificationError(
                            404,
                            "RESOURCE_NOT_FOUND",
                            "Notification was not found.",
                            access_denied=True,
                        )
                    ),
                ),
            ),
        )
        try:
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                for path, body, service_patch in attempts:
                    audit_sink.events.clear()
                    with service_patch:
                        if body is None:
                            response = await client.post(path)
                        else:
                            response = await client.post(path, json=body)
                    self.assertEqual(response.status_code, 404, response.text)
                    self.assertTrue(audit_sink.committed)
                    self.assertEqual(len(audit_sink.events), 1)
                    self.assertEqual(audit_sink.events[0].outcome, "denied")
        finally:
            app.dependency_overrides.clear()
            app.dependency_overrides.update(old_overrides)
            if old_audit_factory is None:
                del app.state.audit_session_factory
            else:
                app.state.audit_session_factory = old_audit_factory


@skipUnless(ML215_TEST_DATABASE_URL, "Set ML215_TEST_DATABASE_URL to a migrated disposable database")
class MedicationGrantDenialPostgresTests(IsolatedAsyncioTestCase):
    """Exercise the real medication read_access path with no medication_logs grant."""

    async def asyncSetUp(self):
        self.engine = create_async_engine(ML215_TEST_DATABASE_URL, hide_parameters=True)
        self.addAsyncCleanup(self.engine.dispose)
        self.sessions = async_sessionmaker(
            self.engine, class_=RequestAuditAsyncSession, expire_on_commit=False
        )
        self.patient_id = uuid4()
        self.doctor_id = uuid4()
        self.doctor_uid = f"ml215-medication-doctor-{uuid4()}"
        self.doctor_reference = f"ML215-{uuid4()}"

        async with self.sessions() as session:
            doctor_role = await session.scalar(select(Role).where(Role.code == "doctor"))
            if doctor_role is None:
                doctor_role = Role(code="doctor", label="Doctor")
                session.add(doctor_role)
                await session.flush()

            session.add_all(
                [
                    User(
                        id=self.patient_id,
                        firebase_uid=f"ml215-patient-{uuid4()}",
                        display_name="Synthetic medication patient",
                        status="active",
                    ),
                    User(
                        id=self.doctor_id,
                        firebase_uid=self.doctor_uid,
                        display_name="Synthetic medication doctor",
                        status="active",
                    ),
                ]
            )
            await session.flush()
            session.add_all(
                [
                    UserRole(user_id=self.doctor_id, role_id=doctor_role.id),
                    ProfessionalProfile(
                        user_id=self.doctor_id,
                        role="doctor",
                        doctor_reference=self.doctor_reference,
                        registration_number=f"REG-{uuid4()}",
                        verification_status="approved",
                    ),
                ]
            )
            await session.commit()

    async def test_doctor_without_medication_logs_grant_gets_concealed_404_and_denied_audit(self):
        async def database(request: Request):
            async with self.sessions() as session:
                session.info["api_request"] = request
                yield session

        async def authenticated_doctor(
            request: Request, session=Depends(get_session)
        ):
            request.state.audit_actor_user_id = self.doctor_id
            return await session.get(User, self.doctor_id)

        previous_overrides = app.dependency_overrides.copy()
        previous_audit_factory = getattr(app.state, "audit_session_factory", None)
        app.dependency_overrides.update(
            {
                get_session: database,
                get_current_user: authenticated_doctor,
                require_authenticated_rate_limit: lambda: None,
            }
        )
        app.state.audit_session_factory = self.sessions

        try:
            with patch.object(
                medication_service.repository,
                "list_schedules",
                new=AsyncMock(return_value=([], 0)),
            ) as list_schedules:
                async with AsyncClient(
                    transport=ASGITransport(app=app), base_url="http://test"
                ) as client:
                    response = await client.get(
                        f"/api/v1/patients/{self.patient_id}/medication-schedules"
                    )

            self.assertEqual(response.status_code, 404, response.text)
            body = response.json()
            self.assertEqual(body["code"], "RESOURCE_NOT_FOUND")
            self.assertEqual(body["message"], "Medication resource was not found.")
            self.assertEqual(body["request_id"], response.headers["x-request-id"])
            self.assertEqual(
                set(body), {"code", "message", "field_errors", "request_id"}
            )
            self.assertNotIn("items", body)
            list_schedules.assert_not_awaited()

            async with self.sessions() as session:
                event = await session.scalar(
                    select(AuditEvent).where(
                        AuditEvent.request_id == response.headers["x-request-id"],
                        AuditEvent.action == "api.request",
                    )
                )
            self.assertIsNotNone(event)
            self.assertEqual(event.outcome, "denied")
            self.assertEqual(event.actor_user_id, self.doctor_id)
        finally:
            app.dependency_overrides.clear()
            app.dependency_overrides.update(previous_overrides)
            if previous_audit_factory is None:
                del app.state.audit_session_factory
            else:
                app.state.audit_session_factory = previous_audit_factory
