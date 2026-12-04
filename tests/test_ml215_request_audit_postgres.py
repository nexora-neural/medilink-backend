"""Request middleware evidence using the application and a disposable database."""

import hashlib
import os
import re
import tempfile
from datetime import UTC, date, datetime
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, skipUnless
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from fastapi import Depends, HTTPException, Request
from httpx import ASGITransport, AsyncClient
from pypdf import PdfWriter
from sqlalchemy import delete, func, select
from sqlalchemy import event as sqlalchemy_event
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database.base import Base
from app.database.session import RequestAuditAsyncSession, RequestAuditSyncSession, get_session
from app.main import app
from app.modules.audit.models import AuditEvent
from app.modules.consent.models import AccessGrant
from app.modules.documents import storage as document_storage
from app.modules.documents.models import Document
from app.modules.documents.reconcile import MIN_AGE_SECONDS, inventory, quarantine
from app.modules.identity.auth import get_current_user, get_verified_identity
from app.modules.identity.models import Role, User, UserRole
from app.modules.identity.request_limits import (
    require_authenticated_rate_limit,
    require_resolution_rate_limit,
    require_upload_rate_limit,
)
from app.modules.organizations.models import Organization, OrganizationMembership
from app.modules.prescriptions import repository as prescription_repository
from app.modules.prescriptions.core_models import Prescription
from app.modules.prescriptions.models import PrescriptionSharesModel
from app.modules.prescriptions.schemas import PrescriptionInput
from app.modules.profiles.models import PatientProfile, ProfessionalProfile
from app.modules.vaccinations.models import Vaccination

URL = os.getenv("ML215_TEST_DATABASE_URL")


@skipUnless(URL, "Set ML215_TEST_DATABASE_URL to a migrated disposable database")
class RequestAuditPostgresTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine(URL, hide_parameters=True)
        self.addAsyncCleanup(self.engine.dispose)
        self.sessions = async_sessionmaker(
            self.engine, class_=RequestAuditAsyncSession, expire_on_commit=False
        )
        self.actor_id = uuid4()
        self.actor_uid = f"ml215-{uuid4()}"
        async with self.sessions() as session:
            session.add(
                User(
                    id=self.actor_id,
                    firebase_uid=self.actor_uid,
                    display_name="Synthetic audit user",
                    status="active",
                )
            )
            await session.commit()

    async def test_preflight_persists_request_audit(self):
        previous = getattr(app.state, "audit_session_factory", None)
        app.state.audit_session_factory = self.sessions
        try:
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                response = await client.options(
                    "/api/v1/patients/synthetic/vaccinations",
                    headers={
                        "Origin": "http://localhost:4200",
                        "Access-Control-Request-Method": "POST",
                    },
                )
            self.assertEqual(response.status_code, 200)
            async with self.sessions() as session:
                event = await session.scalar(
                    select(AuditEvent).where(
                        AuditEvent.request_id == response.headers["x-request-id"],
                        AuditEvent.action == "api.request",
                    )
                )
                self.assertIsNotNone(event)
                self.assertEqual(event.outcome, "success")
                self.assertEqual(event.metadata_["method"], "OPTIONS")
        finally:
            if previous is None:
                del app.state.audit_session_factory
            else:
                app.state.audit_session_factory = previous

    async def test_vaccination_wrong_organization_persists_denied(self):
        original = SimpleNamespace(
            patient_user_id=uuid4(),
            recorded_by=self.actor_id,
            source="doctor",
            organization_id=uuid4(),
        )

        async def database():
            async with self.sessions() as session:
                yield session

        async def identity():
            return {"uid": self.actor_uid}

        async def allow_rate_limit():
            return None

        previous = getattr(app.state, "audit_session_factory", None)
        app.state.audit_session_factory = self.sessions
        try:
            with (
                patch.dict(
                    app.dependency_overrides,
                    {
                        get_session: database,
                        get_verified_identity: identity,
                        require_authenticated_rate_limit: allow_rate_limit,
                    },
                ),
                patch(
                    "app.modules.vaccinations.service.repository.lock_vaccination",
                    new=AsyncMock(return_value=original),
                ),
                patch(
                    "app.modules.vaccinations.service._access",
                    new=AsyncMock(return_value=("doctor", uuid4())),
                ),
            ):
                async with AsyncClient(
                    transport=ASGITransport(app=app), base_url="http://test"
                ) as client:
                    response = await client.post(
                        f"/api/v1/vaccinations/{uuid4()}/versions",
                        headers={"Idempotency-Key": "synthetic-key-123"},
                        json={
                            "consultation_id": str(uuid4()),
                            "vaccine_name": "Synthetic",
                            "administered_on": "2026-01-10",
                            "reason": "Correction",
                        },
                    )
            self.assertEqual(response.status_code, 404, response.text)
            async with self.sessions() as session:
                event = await session.scalar(
                    select(AuditEvent).where(
                        AuditEvent.request_id == response.headers["x-request-id"],
                        AuditEvent.action == "api.request",
                    )
                )
                self.assertIsNotNone(event)
                self.assertEqual(event.outcome, "denied")
        finally:
            if previous is None:
                del app.state.audit_session_factory
            else:
                app.state.audit_session_factory = previous

    async def test_api_and_health_routes_are_audited(self):
        previous = getattr(app.state, "audit_session_factory", None)
        app.state.audit_session_factory = self.sessions
        try:
            with (
                patch("app.api.router.check_database_connection", new=AsyncMock()),
                patch("app.main.check_database_connection", new=AsyncMock()),
            ):
                async with AsyncClient(
                    transport=ASGITransport(app=app), base_url="http://test"
                ) as client:
                    unknown = await client.get("/api/v1/synthetic-private/health")
                    api_health = await client.get("/api/v1/health/database")
                    process_health = await client.get("/health")
                    database_health = await client.get("/health/database")
            self.assertEqual(unknown.status_code, 404)
            self.assertEqual(api_health.status_code, 200)
            self.assertEqual(process_health.status_code, 200)
            self.assertEqual(database_health.status_code, 200)
            async with self.sessions() as session:
                responses = {
                    "unknown": unknown,
                    "api_health": api_health,
                    "process_health": process_health,
                    "database_health": database_health,
                }
                events = {
                    name: await session.scalar(
                        select(AuditEvent).where(
                            AuditEvent.request_id == response.headers["x-request-id"],
                            AuditEvent.action == "api.request",
                        )
                    )
                    for name, response in responses.items()
                }
            unknown_event = events["unknown"]
            self.assertIsNotNone(unknown_event)
            self.assertEqual(unknown_event.outcome, "failed")
            self.assertEqual(unknown_event.metadata_["route"], "unmatched")
            self.assertNotIn("synthetic-private", str(unknown_event.metadata_))
            for name in ("api_health", "process_health", "database_health"):
                self.assertIsNotNone(events[name], name)
                self.assertEqual(events[name].outcome, "success", name)
            self.assertEqual(events["api_health"].metadata_["route"], "/health/database")
            self.assertEqual(events["process_health"].metadata_["route"], "/health")
            self.assertEqual(events["database_health"].metadata_["route"], "/health/database")
        finally:
            if previous is None:
                del app.state.audit_session_factory
            else:
                app.state.audit_session_factory = previous

    async def test_hidden_measurement_vaccination_and_share_are_audited_as_denied(self):
        patient_id, prescription_id, share_id = uuid4(), uuid4(), uuid4()
        now = datetime.now(UTC)
        async with self.sessions() as session:
            session.add(
                User(
                    id=patient_id,
                    firebase_uid=f"ml215-patient-{uuid4()}",
                    display_name="Synthetic hidden patient",
                    status="active",
                )
            )
            await session.flush()
            session.add(
                PatientProfile(
                    user_id=patient_id,
                    date_of_birth=date(1980, 1, 1),
                    sex="female",
                )
            )
            await session.flush()
            session.add(
                Prescription(
                    id=prescription_id,
                    patient_user_id=patient_id,
                    prescriber_user_id=self.actor_id,
                    source="doctor",
                    status="draft",
                    created_by=self.actor_id,
                )
            )
            session.add(
                PrescriptionSharesModel(
                    id=share_id,
                    prescription_id=prescription_id,
                    patient_user_id=patient_id,
                    claim_token_hash=uuid4().hex,
                    status="created",
                    claim_expires_at=now,
                )
            )
            await session.commit()

        async def database():
            async with self.sessions() as session:
                yield session

        async def identity():
            return {"uid": self.actor_uid}

        async def allow_rate_limit():
            return None

        previous = getattr(app.state, "audit_session_factory", None)
        app.state.audit_session_factory = self.sessions
        try:
            overrides = {
                get_verified_identity: identity,
                get_session: database,
                require_authenticated_rate_limit: allow_rate_limit,
            }
            with patch.dict(app.dependency_overrides, overrides):
                async with AsyncClient(
                    transport=ASGITransport(app=app), base_url="http://test"
                ) as client:
                    responses = []
                    for resource, hidden_url, missing_url in (
                        (
                            "measurement",
                            f"/api/v1/patients/{patient_id}/measurements",
                            f"/api/v1/patients/{uuid4()}/measurements",
                        ),
                        (
                            "vaccination",
                            f"/api/v1/patients/{patient_id}/vaccinations",
                            f"/api/v1/patients/{uuid4()}/vaccinations",
                        ),
                        (
                            "share",
                            f"/api/v1/prescription-shares/{share_id}",
                            f"/api/v1/prescription-shares/{uuid4()}",
                        ),
                    ):
                        hidden = await client.get(hidden_url)
                        missing = await client.get(missing_url)
                        self.assertEqual((hidden.status_code, missing.status_code), (404, 404))
                        self.assertEqual(hidden.json()["code"], missing.json()["code"])
                        self.assertEqual(hidden.json()["message"], missing.json()["message"])
                        responses.extend(
                            ((resource, hidden, "denied"), (resource, missing, "failed"))
                        )

            async with self.sessions() as session:
                for resource, response, outcome in responses:
                    event = await session.scalar(
                        select(AuditEvent).where(
                            AuditEvent.request_id == response.headers["x-request-id"],
                            AuditEvent.action == "api.request",
                        )
                    )
                    self.assertIsNotNone(event, resource)
                    self.assertEqual(event.actor_user_id, self.actor_id, resource)
                    self.assertEqual(event.outcome, outcome, resource)
        finally:
            if previous is None:
                del app.state.audit_session_factory
            else:
                app.state.audit_session_factory = previous

    async def test_hidden_and_missing_document_have_same_response_but_distinct_audit(self):
        owner_id, document_id = uuid4(), uuid4()
        async with self.sessions() as session:
            session.add(
                User(
                    id=owner_id,
                    firebase_uid=f"ml215-{uuid4()}",
                    display_name="Synthetic owner",
                    status="active",
                )
            )
            await session.flush()
            session.add(
                Document(
                    id=document_id,
                    owner_user_id=owner_id,
                    uploaded_by=owner_id,
                    source="patient",
                    document_type="report",
                    original_filename="synthetic.pdf",
                    storage_key=uuid4().hex,
                    media_type="application/pdf",
                    byte_size=1,
                )
            )
            await session.commit()

        async def database():
            async with self.sessions() as session:
                yield session

        async def actor(request: Request):
            request.state.audit_actor_user_id = self.actor_id
            async with self.sessions() as session:
                return await session.get(User, self.actor_id)

        previous = getattr(app.state, "audit_session_factory", None)
        app.state.audit_session_factory = self.sessions
        try:
            with patch.dict(
                app.dependency_overrides, {get_current_user: actor, get_session: database}
            ):
                async with AsyncClient(
                    transport=ASGITransport(app=app), base_url="http://test"
                ) as client:
                    hidden = await client.get(f"/api/v1/documents/{document_id}")
                    absent = await client.get(f"/api/v1/documents/{uuid4()}")
                    self.assertEqual((hidden.status_code, absent.status_code), (404, 404))
                    self.assertEqual(hidden.json()["code"], absent.json()["code"])
                    self.assertEqual(hidden.json()["message"], absent.json()["message"])
                    async with self.sessions() as session:
                        for response, outcome in ((hidden, "denied"), (absent, "failed")):
                            event = await session.scalar(
                                select(AuditEvent).where(
                                    AuditEvent.request_id == response.headers["x-request-id"],
                                    AuditEvent.action == "api.request",
                                )
                            )
                            self.assertIsNotNone(event)
                            self.assertEqual(event.actor_user_id, self.actor_id)
                            self.assertEqual(event.outcome, outcome)
        finally:
            if previous is None:
                del app.state.audit_session_factory
            else:
                app.state.audit_session_factory = previous

    async def test_success_denial_and_failure_are_recorded_without_request_payload(self):
        state = {"outcome": "success"}

        async def actor(request: Request):
            request.state.audit_actor_user_id = self.actor_id
            if state["outcome"] == "denied":
                raise HTTPException(status_code=403, detail="Denied")
            return SimpleNamespace(id=self.actor_id, status="active")

        async def database():
            async with self.sessions() as session:
                yield session

        previous = getattr(app.state, "audit_session_factory", None)
        app.state.audit_session_factory = self.sessions
        try:
            with patch.dict(
                app.dependency_overrides, {get_current_user: actor, get_session: database}
            ):
                async with AsyncClient(
                    transport=ASGITransport(app=app), base_url="http://test"
                ) as client:
                    for outcome in ("success", "denied", "failed"):
                        state["outcome"] = outcome
                        listing = AsyncMock(return_value=([], 0))
                        if outcome == "failed":
                            listing.side_effect = RuntimeError("synthetic clinical exception")
                        with patch(
                            "app.modules.organizations.service.repository.list_organizations",
                            listing,
                        ):
                            response = await client.get(
                                "/api/v1/organizations?q=synthetic-secret-query",
                                headers={"Authorization": "Bearer synthetic-secret-token"},
                            )
                        self.assertEqual(
                            response.status_code,
                            {"success": 200, "denied": 403, "failed": 500}[outcome],
                        )
                        async with self.sessions() as session:
                            rows = (
                                await session.scalars(
                                    select(AuditEvent).where(
                                        AuditEvent.request_id == response.headers["x-request-id"],
                                        AuditEvent.action == "api.request",
                                    )
                                )
                            ).all()
                        self.assertEqual(len(rows), 1)
                        event = rows[0]
                        self.assertEqual(event.actor_user_id, self.actor_id)
                        self.assertEqual(event.outcome, outcome)
                        self.assertEqual(event.metadata_["status_code"], response.status_code)
                        for secret in (
                            "synthetic-secret-query",
                            "synthetic-secret-token",
                            "synthetic clinical exception",
                        ):
                            self.assertNotIn(secret, str(event.metadata_))
        finally:
            if previous is None:
                del app.state.audit_session_factory
            else:
                app.state.audit_session_factory = previous

    async def test_document_upload_audit_transaction_and_filesystem_reconciliation(self):
        async with self.sessions() as session:
            role = await session.scalar(select(Role).where(Role.code == "patient"))
            if role is None:
                role = Role(code="patient", label="patient")
                session.add(role)
                await session.flush()
            session.add(UserRole(user_id=self.actor_id, role_id=role.id))
            session.add(
                PatientProfile(
                    user_id=self.actor_id,
                    date_of_birth=date(1990, 1, 1),
                    sex="female",
                )
            )
            await session.commit()

        async def database(request: Request):
            async with self.sessions() as session:
                session.info["api_request"] = request
                yield session

        async def actor(request: Request, session=Depends(get_session)):
            request.state.audit_actor_user_id = self.actor_id
            return await session.get(User, self.actor_id)

        previous_factory = getattr(app.state, "audit_session_factory", None)
        app.state.audit_session_factory = self.sessions

        def restore_audit_factory():
            if previous_factory is None:
                if hasattr(app.state, "audit_session_factory"):
                    del app.state.audit_session_factory
            else:
                app.state.audit_session_factory = previous_factory

        self.addCleanup(restore_audit_factory)
        with tempfile.TemporaryDirectory(prefix="ml215-private-upload-") as directory:
            root = Path(directory)
            client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
            self.addAsyncCleanup(client.aclose)
            with (
                patch.object(document_storage, "_root", return_value=root),
                patch.dict(
                    app.dependency_overrides,
                    {
                        get_session: database,
                        get_current_user: actor,
                        require_upload_rate_limit: lambda: None,
                    },
                ),
            ):
                pdf = PdfWriter()
                pdf.add_blank_page(width=72, height=72)
                stream = BytesIO()
                pdf.write(stream)
                pdf_bytes = stream.getvalue()

                successful = await client.post(
                    f"/api/v1/patients/{self.actor_id}/documents",
                    data={"document_type": "prescription"},
                    files={"file": ("synthetic.pdf", pdf_bytes, "application/pdf")},
                )
                self.assertEqual(successful.status_code, 201, successful.text)
                successful_id = successful.headers["x-request-id"]
                async with self.sessions() as session:
                    successful_document = await session.get(Document, successful.json()["id"])
                    successful_request = await session.scalar(
                        select(AuditEvent).where(
                            AuditEvent.request_id == successful_id,
                            AuditEvent.action == "api.request",
                        )
                    )
                    successful_business = await session.scalar(
                        select(AuditEvent).where(
                            AuditEvent.request_id == successful_id,
                            AuditEvent.action == "document.upload",
                        )
                    )
                self.assertIsNotNone(successful_document)
                self.assertIsNotNone(successful_request)
                self.assertIsNotNone(successful_business)
                self.assertEqual(successful_request.actor_user_id, self.actor_id)
                self.assertEqual(successful_request.outcome, "success")
                self.assertEqual(successful_request.metadata_["status_code"], 201)
                self.assertEqual(successful_business.target_id, successful_document.id)
                stored_file = document_storage.get_download_path(successful_document.storage_key)
                self.assertEqual(stored_file.read_bytes(), pdf_bytes)

                def fail_transaction_with_request_audit(session):
                    if session.info.get("api_request_audit_pending") is not None:
                        raise RuntimeError("synthetic request-audit commit failure")

                sqlalchemy_event.listen(
                    RequestAuditSyncSession,
                    "before_commit",
                    fail_transaction_with_request_audit,
                )
                try:
                    failed = await client.post(
                        f"/api/v1/patients/{self.actor_id}/documents",
                        data={"document_type": "prescription"},
                        files={"file": ("synthetic-failed.pdf", pdf_bytes, "application/pdf")},
                    )
                finally:
                    sqlalchemy_event.remove(
                        RequestAuditSyncSession,
                        "before_commit",
                        fail_transaction_with_request_audit,
                    )

                self.assertEqual(failed.status_code, 500, failed.text)
                failed_id = failed.headers["x-request-id"]
                async with self.sessions() as session:
                    failed_request = await session.scalar(
                        select(AuditEvent).where(
                            AuditEvent.request_id == failed_id,
                            AuditEvent.action == "api.request",
                        )
                    )
                    failed_business = await session.scalar(
                        select(AuditEvent).where(
                            AuditEvent.request_id == failed_id,
                            AuditEvent.action == "document.upload",
                        )
                    )
                    documents = (
                        await session.scalars(
                            select(Document).where(Document.patient_user_id == self.actor_id)
                        )
                    ).all()
                    references = {item.storage_key: str(item.id) for item in documents}
                self.assertIsNotNone(failed_request)
                self.assertEqual(failed_request.outcome, "failed")
                self.assertEqual(failed_request.metadata_["status_code"], 500)
                self.assertIsNone(failed_business)
                self.assertEqual(len(documents), 1)

                orphan_files = [
                    item
                    for item in root.iterdir()
                    if item.is_file() and item.name not in references
                ]
                self.assertEqual(len(orphan_files), 1)
                old_time = datetime.now(UTC).timestamp() - MIN_AGE_SECONDS - 5
                os.utime(orphan_files[0], (old_time, old_time))
                orphans, missing = inventory(root, references, datetime.now(UTC).timestamp())
                self.assertEqual(orphans, [orphan_files[0].name])
                self.assertEqual(missing, [])
                quarantine(root, orphans)
                self.assertEqual(
                    (root / ".quarantine" / orphan_files[0].name).read_bytes(), pdf_bytes
                )
                self.assertEqual(
                    inventory(root, references, datetime.now(UTC).timestamp()),
                    ([], []),
                )

    async def test_profile_qr_adherence_and_admin_routes_have_actor_audit(self):
        patient_id, doctor_id, admin_id = uuid4(), uuid4(), uuid4()
        patient_uid, doctor_uid, admin_uid = (f"ml215-{uuid4()}" for _ in range(3))
        doctor_reference = f"ml215-{uuid4()}"
        organization_id, membership_id = uuid4(), uuid4()
        async with self.sessions() as session:
            role_ids = {}
            for code in ("patient", "doctor", "super_admin"):
                role = await session.scalar(select(Role).where(Role.code == code))
                if role is None:
                    role = Role(code=code, label=code)
                    session.add(role)
                    await session.flush()
                role_ids[code] = role.id
            patient = User(
                id=patient_id,
                firebase_uid=patient_uid,
                display_name="Synthetic audit patient",
                status="active",
            )
            doctor = User(
                id=doctor_id,
                firebase_uid=doctor_uid,
                display_name="Synthetic audit doctor",
                status="active",
            )
            admin = User(
                id=admin_id,
                firebase_uid=admin_uid,
                display_name="Synthetic audit administrator",
                status="active",
            )
            organization = Organization(
                id=organization_id,
                name=f"Synthetic audit organization {uuid4()}",
                type="clinic",
                status="active",
            )
            session.add_all([patient, doctor, admin, organization])
            await session.flush()
            session.add_all(
                [
                    UserRole(user_id=patient_id, role_id=role_ids["patient"]),
                    UserRole(user_id=doctor_id, role_id=role_ids["doctor"]),
                    UserRole(user_id=admin_id, role_id=role_ids["super_admin"]),
                    PatientProfile(
                        user_id=patient_id, date_of_birth=date(1990, 1, 1), sex="female"
                    ),
                    ProfessionalProfile(
                        user_id=doctor_id,
                        role="doctor",
                        doctor_reference=doctor_reference,
                        registration_number="ML215-SYNTHETIC-REG",
                        verification_status="approved",
                    ),
                    OrganizationMembership(
                        id=membership_id,
                        user_id=doctor_id,
                        organization_id=organization_id,
                        role="doctor",
                        status="pending",
                    ),
                ]
            )
            await session.commit()

            base_prescription = {
                "claimed_prescriber": "Synthetic clinician",
                "starts_on": "2026-12-01",
                "ends_on": "2026-12-31",
                "items": [
                    {
                        "medicine_name_snapshot": "Synthetic medicine",
                        "dose_text": "One tablet",
                        "frequency": "daily",
                        "duration_days": 30,
                        "quantity": 30,
                        "quantity_unit": "tablet",
                        "is_prn": False,
                    }
                ],
            }
            patient_prescription = await prescription_repository.create_prescription_draft(
                session,
                patient_id=patient_id,
                actor_id=patient_id,
                source="patient",
                payload=PrescriptionInput.model_validate(base_prescription),
            )
            patient_prescription.status = "active"
            patient_prescription.issued_at = datetime.now(UTC)
            reissue_prescription = await prescription_repository.create_prescription_draft(
                session,
                patient_id=patient_id,
                actor_id=patient_id,
                source="patient",
                payload=PrescriptionInput.model_validate(
                    {
                        **base_prescription,
                        "items": [
                            {
                                **base_prescription["items"][0],
                                "medicine_name_snapshot": "Synthetic reissue medicine",
                            }
                        ],
                    }
                ),
            )
            reissue_prescription.status = "active"
            reissue_prescription.issued_at = datetime.now(UTC)
            await session.commit()
            patient_prescription_id = patient_prescription.id
            reissue_prescription_id = reissue_prescription.id

        current = {"id": patient_id}

        async def database(request: Request):
            async with self.sessions() as session:
                session.info["api_request"] = request
                yield session

        async def actor(request: Request, session=Depends(get_session)):
            request.state.audit_actor_user_id = current["id"]
            return await session.get(User, current["id"])

        def identity():
            user_ids = {
                patient_id: patient_uid,
                doctor_id: doctor_uid,
                admin_id: admin_uid,
            }
            return {"uid": user_ids[current["id"]]}

        previous = getattr(app.state, "audit_session_factory", None)
        app.state.audit_session_factory = self.sessions
        try:
            with patch.dict(
                app.dependency_overrides,
                {
                    get_current_user: actor,
                    get_verified_identity: identity,
                    get_session: database,
                    require_authenticated_rate_limit: lambda: None,
                    require_resolution_rate_limit: lambda: None,
                    require_upload_rate_limit: lambda: None,
                },
            ):
                async with AsyncClient(
                    transport=ASGITransport(app=app), base_url="http://test"
                ) as client:
                    profile_read = await client.get("/api/v1/me")
                    self.assertEqual(profile_read.status_code, 200, profile_read.text)
                    profile_update = await client.patch(
                        "/api/v1/me", json={"display_name": "Synthetic patient updated"}
                    )
                    self.assertEqual(profile_update.status_code, 200, profile_update.text)
                    qr_resolved = await client.post(
                        "/api/v1/doctor-qr/resolve",
                        json={"doctor_reference": doctor_reference},
                    )
                    self.assertEqual(qr_resolved.status_code, 200, qr_resolved.text)
                    self.assertEqual(qr_resolved.json()["user_id"], str(doctor_id))
                    adherence = await client.get(
                        f"/api/v1/patients/{patient_id}/adherence",
                        params={
                            "from": "2026-12-01T00:00:00Z",
                            "to": "2026-12-02T00:00:00Z",
                        },
                    )
                    self.assertEqual(adherence.status_code, 200, adherence.text)
                    denied_admin = await client.get("/api/v1/admin/jobs")
                    self.assertEqual(denied_admin.status_code, 403, denied_admin.text)

                    current["id"] = doctor_id
                    doctor_qr = await client.get("/api/v1/me/doctor-qr")
                    self.assertEqual(doctor_qr.status_code, 200, doctor_qr.text)
                    pdf = PdfWriter()
                    pdf.add_blank_page(width=72, height=72)
                    pdf_stream = BytesIO()
                    pdf.write(pdf_stream)

                    async def save_verification_document(upload):
                        content = await upload.read()
                        return uuid4().hex, len(content), hashlib.sha256(content).hexdigest()

                    with patch(
                        "app.modules.documents.service.storage.save",
                        new=AsyncMock(side_effect=save_verification_document),
                    ):
                        verification_document = await client.post(
                            "/api/v1/me/verification-documents",
                            data={"document_type": "verification_evidence"},
                            files={
                                "file": (
                                    "synthetic-verification.pdf",
                                    pdf_stream.getvalue(),
                                    "application/pdf",
                                )
                            },
                        )
                    self.assertEqual(
                        verification_document.status_code,
                        201,
                        verification_document.text,
                    )
                    unchanged_profile = await client.put(
                        "/api/v1/me/professional-profile",
                        json={
                            "role": "doctor",
                            "registration_number": "ML215-SYNTHETIC-REG",
                            "specialty": "Synthetic audit specialty",
                        },
                    )
                    self.assertEqual(unchanged_profile.status_code, 200, unchanged_profile.text)
                    self.assertEqual(
                        unchanged_profile.json()["specialty"], "Synthetic audit specialty"
                    )

                    current["id"] = patient_id
                    discontinued = await client.post(
                        f"/api/v1/prescriptions/{patient_prescription_id}/discontinue",
                        json={"reason": "Synthetic patient discontinuation"},
                    )
                    self.assertEqual(discontinued.status_code, 201, discontinued.text)
                    reissued = await client.post(
                        f"/api/v1/prescriptions/{reissue_prescription_id}/reissues",
                        json={
                            "reason": "Synthetic patient reissue",
                            "claimed_prescriber": "Synthetic clinician",
                            "starts_on": "2026-12-01",
                            "ends_on": "2026-12-31",
                            "items": [
                                {
                                    "medicine_name_snapshot": "Synthetic reissued medicine",
                                    "dose_text": "One capsule",
                                    "frequency": "daily",
                                    "duration_days": 30,
                                    "quantity": 30,
                                    "quantity_unit": "capsule",
                                    "is_prn": False,
                                }
                            ],
                        },
                    )
                    self.assertEqual(reissued.status_code, 201, reissued.text)

                    current["id"] = admin_id
                    jobs = await client.get("/api/v1/admin/jobs")
                    audit_page = await client.get("/api/v1/admin/audit-events")
                    memberships = await client.get("/api/v1/admin/memberships")
                    decision = await client.post(
                        f"/api/v1/admin/memberships/{membership_id}/decision",
                        json={"status": "approved", "reason": "Synthetic audit probe"},
                    )
                    for response in (jobs, audit_page, memberships):
                        self.assertEqual(response.status_code, 200, response.text)
                    self.assertEqual(decision.status_code, 201, decision.text)

            expected = (
                (profile_read, patient_id, "success"),
                (profile_update, patient_id, "success"),
                (qr_resolved, patient_id, "success"),
                (adherence, patient_id, "success"),
                (denied_admin, patient_id, "denied"),
                (doctor_qr, doctor_id, "success"),
                (verification_document, doctor_id, "success"),
                (unchanged_profile, doctor_id, "success"),
                (discontinued, patient_id, "success"),
                (reissued, patient_id, "success"),
                (jobs, admin_id, "success"),
                (audit_page, admin_id, "success"),
                (memberships, admin_id, "success"),
                (decision, admin_id, "success"),
            )
            async with self.sessions() as session:
                for response, actor_id, outcome in expected:
                    event = await session.scalar(
                        select(AuditEvent).where(
                            AuditEvent.request_id == response.headers["x-request-id"],
                            AuditEvent.action == "api.request",
                        )
                    )
                    self.assertIsNotNone(event, response.request.url.path)
                    self.assertEqual(event.actor_user_id, actor_id)
                    self.assertEqual(event.outcome, outcome)
                    self.assertEqual(event.metadata_["status_code"], response.status_code)
                decision_event = await session.scalar(
                    select(AuditEvent).where(
                        AuditEvent.request_id == decision.headers["x-request-id"],
                        AuditEvent.action == "membership.decision",
                    )
                )
                self.assertIsNotNone(decision_event)
                self.assertEqual(decision_event.actor_user_id, admin_id)
                document_event = await session.scalar(
                    select(AuditEvent).where(
                        AuditEvent.request_id == verification_document.headers["x-request-id"],
                        AuditEvent.action == "document.upload",
                    )
                )
                self.assertIsNotNone(document_event)
                account_event = await session.scalar(
                    select(AuditEvent).where(
                        AuditEvent.request_id == profile_update.headers["x-request-id"],
                        AuditEvent.action == "account.updated",
                    )
                )
                self.assertIsNotNone(account_event)
                profile_event = await session.scalar(
                    select(AuditEvent).where(
                        AuditEvent.request_id == unchanged_profile.headers["x-request-id"],
                        AuditEvent.action == "professional_profile.updated",
                    )
                )
                self.assertIsNotNone(profile_event)
                adherence_event = await session.scalar(
                    select(AuditEvent).where(
                        AuditEvent.request_id == adherence.headers["x-request-id"],
                        AuditEvent.action == "medication_adherence.viewed",
                    )
                )
                self.assertIsNotNone(adherence_event)
                discontinue_event = await session.scalar(
                    select(AuditEvent).where(
                        AuditEvent.request_id == discontinued.headers["x-request-id"],
                        AuditEvent.action == "prescription.discontinue",
                    )
                )
                self.assertIsNotNone(discontinue_event)
                reissue_event = await session.scalar(
                    select(AuditEvent).where(
                        AuditEvent.request_id == reissued.headers["x-request-id"],
                        AuditEvent.action == "prescription.reissue.created",
                    )
                )
                self.assertIsNotNone(reissue_event)
        finally:
            if previous is None:
                del app.state.audit_session_factory
            else:
                app.state.audit_session_factory = previous
            async with self.sessions() as cleanup:
                await cleanup.execute(
                    delete(UserRole).where(
                        UserRole.user_id == admin_id,
                        UserRole.role_id == role_ids["super_admin"],
                    )
                )
                await cleanup.commit()

    async def test_grant_read_revoke_and_concealed_denial_have_audit_evidence(self):
        patient_id, doctor_id, organization_id = uuid4(), uuid4(), uuid4()
        doctor_reference = f"ml215-{uuid4()}"
        patient_uid, doctor_uid = f"ml215-{uuid4()}", f"ml215-{uuid4()}"
        async with self.sessions() as session:
            roles = {}
            for code in ("patient", "doctor"):
                role = await session.scalar(select(Role).where(Role.code == code))
                if role is None:
                    role = Role(code=code, label=code)
                    session.add(role)
                    await session.flush()
                roles[code] = role.id
            session.add_all(
                [
                    User(
                        id=patient_id,
                        firebase_uid=patient_uid,
                        display_name="Synthetic patient",
                        status="active",
                    ),
                    Organization(
                        id=organization_id,
                        name=f"Synthetic clinic {uuid4()}",
                        type="hospital",
                        status="active",
                    ),
                    User(
                        id=doctor_id,
                        firebase_uid=doctor_uid,
                        display_name="Synthetic doctor",
                        status="active",
                    ),
                ]
            )
            await session.flush()
            session.add_all(
                [
                    UserRole(user_id=patient_id, role_id=roles["patient"]),
                    UserRole(user_id=doctor_id, role_id=roles["doctor"]),
                    PatientProfile(
                        user_id=patient_id, date_of_birth=date(1990, 1, 1), sex="female"
                    ),
                    ProfessionalProfile(
                        user_id=doctor_id,
                        role="doctor",
                        doctor_reference=doctor_reference,
                        verification_status="approved",
                    ),
                    OrganizationMembership(
                        user_id=doctor_id,
                        organization_id=organization_id,
                        role="doctor",
                        status="approved",
                    ),
                ]
            )
            await session.commit()

        current = {"id": patient_id}

        async def database(request: Request):
            async with self.sessions() as session:
                session.info["api_request"] = request
                yield session

        async def actor(request: Request):
            request.state.audit_actor_user_id = current["id"]
            async with self.sessions() as session:
                return await session.get(User, current["id"])

        def identity():
            return {"uid": patient_uid if current["id"] == patient_id else doctor_uid}

        previous = getattr(app.state, "audit_session_factory", None)
        app.state.audit_session_factory = self.sessions
        try:
            with patch.dict(
                app.dependency_overrides,
                {
                    get_current_user: actor,
                    get_verified_identity: identity,
                    get_session: database,
                    require_authenticated_rate_limit: lambda: None,
                },
            ):
                async with AsyncClient(
                    transport=ASGITransport(app=app), base_url="http://test"
                ) as client:
                    grant_payload = {
                        "doctor_reference": doctor_reference,
                        "organization_id": str(organization_id),
                        "categories": [
                            "history_allergies",
                            "medication_logs",
                            "measurements_vaccinations",
                        ],
                        "duration_hours": 24,
                        "allow_consultation": True,
                    }

                    def fail_request_audit_commit(session):
                        if session.info.get("api_request") is not None:
                            raise RuntimeError("synthetic audit-store outage")

                    sqlalchemy_event.listen(
                        RequestAuditSyncSession,
                        "before_commit",
                        fail_request_audit_commit,
                    )
                    try:
                        with patch(
                            "app.modules.audit.service.append_event",
                            side_effect=RuntimeError("synthetic audit-store outage"),
                        ):
                            failed_grant = await client.post(
                                "/api/v1/access-grants", json=grant_payload
                            )
                    finally:
                        sqlalchemy_event.remove(
                            RequestAuditSyncSession,
                            "before_commit",
                            fail_request_audit_commit,
                        )
                    self.assertEqual(failed_grant.status_code, 503, failed_grant.text)
                    async with self.sessions() as session:
                        self.assertEqual(
                            (
                                await session.scalars(
                                    select(AccessGrant).where(
                                        AccessGrant.patient_user_id == patient_id
                                    )
                                )
                            ).all(),
                            [],
                        )
                        self.assertIsNone(
                            await session.scalar(
                                select(AuditEvent).where(
                                    AuditEvent.request_id == failed_grant.headers["x-request-id"],
                                    AuditEvent.action == "api.request",
                                )
                            )
                        )

                    grant = await client.post(
                        "/api/v1/access-grants",
                        json=grant_payload,
                    )
                    self.assertEqual(grant.status_code, 201, grant.text)
                    grant_id = grant.json()["grant"]["id"]
                    async with self.sessions() as session:
                        request_event = await session.scalar(
                            select(AuditEvent).where(
                                AuditEvent.request_id == grant.headers["x-request-id"],
                                AuditEvent.action == "api.request",
                            )
                        )
                        business_event = await session.scalar(
                            select(AuditEvent).where(
                                AuditEvent.request_id == grant.headers["x-request-id"],
                                AuditEvent.action == "access_grant.created",
                            )
                        )
                    self.assertIsNotNone(request_event)
                    self.assertEqual(request_event.actor_user_id, patient_id)
                    self.assertEqual(request_event.outcome, "success")
                    self.assertEqual(request_event.metadata_["status_code"], 201)
                    self.assertIsNotNone(business_event)

                    path = f"/api/v1/patients/{patient_id}/clinical-records"
                    created = await client.post(
                        path,
                        json={
                            "type": "condition",
                            "title": "Synthetic condition",
                            "description": "Synthetic private detail",
                            "recorded_at": "2026-11-23T10:00:00+05:30",
                        },
                    )
                    self.assertEqual(created.status_code, 201, created.text)
                    current["id"] = doctor_id
                    allowed = await client.get(path)
                    self.assertEqual(allowed.status_code, 200, allowed.text)
                    self.assertEqual(allowed.json()["total"], 1)
                    dose_path = f"/api/v1/patients/{patient_id}/dose-occurrences"
                    allowed_doses = await client.get(dose_path)
                    self.assertEqual(allowed_doses.status_code, 200, allowed_doses.text)
                    fhir_path = f"/fhir/r4/Patient/{patient_id}"
                    allowed_fhir = await client.get(fhir_path)
                    self.assertEqual(allowed_fhir.status_code, 200, allowed_fhir.text)
                    consultation = await client.post(
                        "/api/v1/consultations", json={"grant_id": grant_id}
                    )
                    self.assertEqual(consultation.status_code, 201, consultation.text)
                    vaccination_payload = {
                        "consultation_id": consultation.json()["id"],
                        "vaccine_name": "Synthetic Tetanus",
                        "administered_on": "2026-12-01",
                        "dose_details": "Dose 1",
                        "next_dose_on": "2027-12-01",
                    }
                    vaccination = await client.post(
                        f"/api/v1/patients/{patient_id}/vaccinations",
                        json=vaccination_payload,
                    )
                    self.assertEqual(vaccination.status_code, 201, vaccination.text)
                    vaccination_id = vaccination.json()["id"]
                    async with self.sessions() as session:
                        request_event = await session.scalar(
                            select(AuditEvent).where(
                                AuditEvent.request_id == vaccination.headers["x-request-id"],
                                AuditEvent.action == "api.request",
                            )
                        )
                        business_event = await session.scalar(
                            select(AuditEvent).where(
                                AuditEvent.request_id == vaccination.headers["x-request-id"],
                                AuditEvent.action == "vaccination.created",
                            )
                        )
                    self.assertIsNotNone(request_event)
                    self.assertEqual(request_event.actor_user_id, doctor_id)
                    self.assertEqual(request_event.outcome, "success")
                    self.assertIsNotNone(business_event)

                    version_payload = {
                        **vaccination_payload,
                        "vaccine_name": "Synthetic Tetanus corrected",
                        "reason": "Synthetic correction",
                    }
                    versioned = await client.post(
                        f"/api/v1/vaccinations/{vaccination_id}/versions",
                        json=version_payload,
                        headers={"Idempotency-Key": "ml215-vaccination-version-01"},
                    )
                    self.assertEqual(versioned.status_code, 201, versioned.text)
                    async with self.sessions() as session:
                        request_event = await session.scalar(
                            select(AuditEvent).where(
                                AuditEvent.request_id == versioned.headers["x-request-id"],
                                AuditEvent.action == "api.request",
                            )
                        )
                        business_event = await session.scalar(
                            select(AuditEvent).where(
                                AuditEvent.request_id == versioned.headers["x-request-id"],
                                AuditEvent.action == "vaccination.corrected",
                            )
                        )
                        original = await session.get(Vaccination, vaccination_id)
                        replacement = await session.get(Vaccination, versioned.json()["id"])
                    self.assertIsNotNone(request_event)
                    self.assertEqual(request_event.actor_user_id, doctor_id)
                    self.assertEqual(request_event.outcome, "success")
                    self.assertIsNotNone(business_event)
                    self.assertEqual(original.status, "superseded")
                    self.assertEqual(str(replacement.supersedes_id), vaccination_id)

                    def fail_vaccination_audit_commit(session):
                        request = session.info.get("api_request")
                        if request is not None and request.url.path.endswith("/vaccinations"):
                            raise RuntimeError("synthetic vaccination audit outage")

                    sqlalchemy_event.listen(
                        RequestAuditSyncSession,
                        "before_commit",
                        fail_vaccination_audit_commit,
                    )
                    try:
                        failed_vaccination = await client.post(
                            f"/api/v1/patients/{patient_id}/vaccinations",
                            json={
                                **vaccination_payload,
                                "vaccine_name": "Synthetic failed vaccination",
                            },
                        )
                    finally:
                        sqlalchemy_event.remove(
                            RequestAuditSyncSession,
                            "before_commit",
                            fail_vaccination_audit_commit,
                        )
                    self.assertEqual(failed_vaccination.status_code, 500)
                    async with self.sessions() as session:
                        failed_row = await session.scalar(
                            select(Vaccination).where(
                                Vaccination.vaccine_name == "Synthetic failed vaccination"
                            )
                        )
                        request_event = await session.scalar(
                            select(AuditEvent).where(
                                AuditEvent.request_id == failed_vaccination.headers["x-request-id"],
                                AuditEvent.action == "api.request",
                            )
                        )
                    self.assertIsNone(failed_row)
                    self.assertIsNotNone(request_event)
                    self.assertEqual(request_event.outcome, "failed")
                    doctor_body = {
                        "type": "condition",
                        "title": "Synthetic doctor condition",
                        "description": "Synthetic clinical detail",
                        "recorded_at": "2026-11-23T10:00:00+05:30",
                        "consultation_id": consultation.json()["id"],
                    }
                    doctor_write = await client.post(path, json=doctor_body)
                    self.assertEqual(doctor_write.status_code, 201, doctor_write.text)
                    current["id"] = patient_id
                    revoked = await client.post(
                        f"/api/v1/access-grants/{grant_id}/revoke",
                        json={"reason": "Synthetic revocation"},
                    )
                    self.assertEqual(revoked.status_code, 201, revoked.text)
                    current["id"] = doctor_id
                    denied = await client.get(path)
                    self.assertEqual(denied.status_code, 404, denied.text)
                    self.assertEqual(denied.json()["code"], "RESOURCE_NOT_FOUND")
                    denied_write = await client.post(path, json=doctor_body)
                    self.assertEqual(denied_write.status_code, 404, denied_write.text)
                    denied_doses = await client.get(dose_path)
                    self.assertEqual(denied_doses.status_code, 404, denied_doses.text)
                    denied_fhir = await client.get(fhir_path)
                    self.assertEqual(denied_fhir.status_code, 404, denied_fhir.text)
                    prescription_id = uuid4()
                    async with self.sessions() as session:
                        session.add(
                            Prescription(
                                id=prescription_id,
                                patient_user_id=patient_id,
                                created_by=patient_id,
                                source="patient",
                                status="draft",
                            )
                        )
                        await session.commit()
                    confirm_hidden = await client.post(
                        f"/api/v1/prescriptions/{prescription_id}/confirm"
                    )
                    confirm_missing = await client.post(f"/api/v1/prescriptions/{uuid4()}/confirm")
                    pdf_hidden = await client.get(f"/api/v1/prescriptions/{prescription_id}/pdf")
                    pdf_missing = await client.get(f"/api/v1/prescriptions/{uuid4()}/pdf")
                    self.assertEqual(
                        (confirm_hidden.status_code, confirm_missing.status_code), (404, 404)
                    )
                    self.assertEqual((pdf_hidden.status_code, pdf_missing.status_code), (404, 404))
                    for key in ("code", "message", "field_errors"):
                        self.assertEqual(confirm_hidden.json()[key], confirm_missing.json()[key])
                        self.assertEqual(pdf_hidden.json()[key], pdf_missing.json()[key])
                    async with self.sessions() as session:
                        self.assertEqual(
                            (await session.get(Prescription, prescription_id)).status, "draft"
                        )
                        for response, expected in (
                            (allowed, "success"),
                            (allowed_doses, "success"),
                            (allowed_fhir, "success"),
                            (doctor_write, "success"),
                            (denied, "denied"),
                            (denied_write, "denied"),
                            (denied_doses, "denied"),
                            (denied_fhir, "denied"),
                            (confirm_hidden, "denied"),
                            (confirm_missing, "failed"),
                            (pdf_hidden, "denied"),
                            (pdf_missing, "failed"),
                        ):
                            event = await session.scalar(
                                select(AuditEvent).where(
                                    AuditEvent.request_id == response.headers["x-request-id"],
                                    AuditEvent.action == "api.request",
                                )
                            )
                            self.assertIsNotNone(event)
                            self.assertEqual(event.actor_user_id, doctor_id)
                            self.assertEqual(event.outcome, expected)
                            self.assertNotIn("Synthetic private detail", str(event.metadata_))
                    current["id"] = patient_id
                    remaining = await client.get(path)
                    self.assertEqual(remaining.status_code, 200, remaining.text)
                    self.assertEqual(remaining.json()["total"], 2)
                    absent = await client.get(f"/api/v1/clinical-records/{uuid4()}")
                    self.assertEqual(absent.status_code, 404, absent.text)
                    async with self.sessions() as session:
                        event = await session.scalar(
                            select(AuditEvent).where(
                                AuditEvent.request_id == absent.headers["x-request-id"],
                                AuditEvent.action == "api.request",
                            )
                        )
                        self.assertIsNotNone(event)
                        self.assertEqual(event.outcome, "failed")
        finally:
            if previous is None:
                del app.state.audit_session_factory
            else:
                app.state.audit_session_factory = previous


@skipUnless(URL, "Set ML215_TEST_DATABASE_URL to a migrated disposable database")
class AllOperationRequestAuditPostgresTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine(URL, hide_parameters=True)
        self.addAsyncCleanup(self.engine.dispose)
        self.sessions = async_sessionmaker(
            self.engine, class_=RequestAuditAsyncSession, expire_on_commit=False
        )

    async def test_authenticated_attempts_for_every_operation_are_audited_without_mutation(self):
        actor_id, firebase_uid = uuid4(), f"ml215-{uuid4()}"
        async with self.sessions() as session:
            session.add(
                User(
                    id=actor_id,
                    firebase_uid=firebase_uid,
                    display_name="Synthetic route-sweep actor",
                    status="active",
                )
            )
            await session.commit()

        async with self.sessions() as session:
            protected_counts = {
                table.name: await session.scalar(select(func.count()).select_from(table))
                for table in Base.metadata.sorted_tables
                if table.name != "audit_events"
            }

        async def database(request: Request):
            async with self.sessions() as session:
                session.info["api_request"] = request
                yield session

        async def identity(request: Request):
            request.state.audit_actor_user_id = actor_id
            return {"uid": firebase_uid}

        operations = sorted(
            (method.upper(), path, spec)
            for path, methods in app.openapi()["paths"].items()
            for method, spec in methods.items()
            if method.lower() in {"get", "post", "put", "patch", "delete"}
        )
        self.assertEqual(len(operations), 137)
        previous = getattr(app.state, "audit_session_factory", None)
        app.state.audit_session_factory = self.sessions
        responses = []
        try:
            with (
                patch.dict(
                    app.dependency_overrides,
                    {
                        get_session: database,
                        get_verified_identity: identity,
                        require_authenticated_rate_limit: lambda: None,
                        require_resolution_rate_limit: lambda: None,
                        require_upload_rate_limit: lambda: None,
                    },
                ),
                patch("app.api.router.check_database_connection", new=AsyncMock()),
                patch("app.main.check_database_connection", new=AsyncMock()),
                patch(
                    "app.modules.integrations.auth.require_integration_rate_limit",
                    new=AsyncMock(),
                ),
            ):
                async with AsyncClient(
                    transport=ASGITransport(app=app), base_url="http://test"
                ) as client:
                    for method, route, spec in operations:
                        path = re.sub(r"\{[^}]+\}", lambda _: str(uuid4()), route)
                        response = await client.request(
                            method,
                            path,
                            headers={"Authorization": "Bearer synthetic-route-sweep-token"},
                        )
                        self.assertIn("x-request-id", response.headers, (method, route))
                        responses.append((method, route, spec, response))

            server_errors = [
                (method, route, response.status_code)
                for method, route, _, response in responses
                if response.status_code >= 500
            ]
            self.assertEqual(server_errors, [], "Authenticated route attempts must not raise 5xx")
            writes_that_succeeded = [
                (method, route, response.status_code)
                for method, route, _, response in responses
                if method in {"POST", "PUT", "PATCH", "DELETE"} and response.status_code < 400
            ]
            self.assertEqual(
                writes_that_succeeded,
                [],
                "Empty synthetic requests must not mutate protected records",
            )

            async with self.sessions() as session:
                observed = set()
                for method, route, spec, response in responses:
                    request_id = response.headers["x-request-id"]
                    self.assertNotIn(request_id, observed)
                    event = await session.scalar(
                        select(AuditEvent).where(
                            AuditEvent.request_id == request_id,
                            AuditEvent.action == "api.request",
                        )
                    )
                    self.assertIsNotNone(event, (method, route, response.status_code))
                    observed.add(request_id)
                    self.assertEqual(event.target_type, "api_route")
                    self.assertEqual(event.metadata_["method"], method)
                    self.assertEqual(
                        event.metadata_["status_code"],
                        response.status_code,
                        (method, route, response.status_code, event.metadata_),
                    )
                    expected_route = (
                        route.removeprefix("/api/v1") if route.startswith("/api/v1/") else route
                    )
                    self.assertEqual(event.metadata_["route"], expected_route)
                    schemes = {
                        scheme for requirement in spec.get("security", []) for scheme in requirement
                    }
                    expected_actor = actor_id if "FirebaseBearer" in schemes else None
                    self.assertEqual(event.actor_user_id, expected_actor, (method, route))
                    self.assertIsNone(event.actor_client_id)
                    self.assertIsNotNone(event.created_at)
                    if response.status_code < 400:
                        self.assertEqual(event.outcome, "success")
                    elif response.status_code in {401, 403}:
                        self.assertEqual(event.outcome, "denied")
                    else:
                        self.assertIn(event.outcome, {"denied", "failed"})
                    if route == "/api/v1/admin/users":
                        self.assertEqual(response.status_code, 403)
                        support_event = await session.scalar(
                            select(AuditEvent).where(
                                AuditEvent.request_id == request_id,
                                AuditEvent.action == "account.support.search",
                            )
                        )
                        self.assertIsNotNone(support_event)
                        self.assertEqual(support_event.actor_user_id, actor_id)
                        self.assertEqual(support_event.outcome, "denied")
                    self.assertNotIn("synthetic-route-sweep-token", str(event.metadata_))
                self.assertEqual(len(observed), len(operations))
                after_counts = {
                    table.name: await session.scalar(select(func.count()).select_from(table))
                    for table in Base.metadata.sorted_tables
                    if table.name != "audit_events"
                }
                self.assertEqual(after_counts, protected_counts)
        finally:
            if previous is None:
                del app.state.audit_session_factory
            else:
                app.state.audit_session_factory = previous

    async def test_unauthenticated_attempts_for_every_openapi_operation_are_audited(self):
        async def database():
            async with self.sessions() as session:
                yield session

        operations = sorted(
            (method.upper(), path)
            for path, methods in app.openapi()["paths"].items()
            for method in methods
            if method.lower() in {"get", "post", "put", "patch", "delete"}
        )
        self.assertEqual(len(operations), 137)
        inventory = (Path(__file__).parents[1] / "docs/ml-215-api-inventory.md").read_text()
        inventory_operations = set(
            re.findall(r"\| `(GET|POST|PUT|PATCH|DELETE) ([^`]+)` \|", inventory)
        )
        self.assertEqual(set(operations), inventory_operations)

        previous = getattr(app.state, "audit_session_factory", None)
        app.state.audit_session_factory = self.sessions
        responses = []
        try:
            with (
                patch.dict(app.dependency_overrides, {get_session: database}),
                patch("app.api.router.check_database_connection", new=AsyncMock()),
                patch("app.main.check_database_connection", new=AsyncMock()),
            ):
                async with AsyncClient(
                    transport=ASGITransport(app=app), base_url="http://test"
                ) as client:
                    for method, route in operations:
                        path = re.sub(r"\{[^}]+\}", lambda _: str(uuid4()), route)
                        response = await client.request(method, path)
                        self.assertIn("x-request-id", response.headers, (method, route))
                        responses.append((method, route, response))

            server_errors = [
                (method, route, response.status_code)
                for method, route, response in responses
                if response.status_code >= 500
            ]
            self.assertEqual(server_errors, [], "Unauthenticated attempts must not raise 5xx")

            async with self.sessions() as session:
                events = {}
                for method, route, response in responses:
                    request_id = response.headers["x-request-id"]
                    self.assertNotIn(request_id, events)
                    event = await session.scalar(
                        select(AuditEvent).where(
                            AuditEvent.request_id == request_id,
                            AuditEvent.action == "api.request",
                        )
                    )
                    self.assertIsNotNone(event, (method, route, response.status_code))
                    events[request_id] = event
                    self.assertEqual(event.target_type, "api_route")
                    self.assertIsNone(event.actor_user_id)
                    self.assertIsNone(event.actor_client_id)
                    expected_route = (
                        route.removeprefix("/api/v1") if route.startswith("/api/v1/") else route
                    )
                    self.assertEqual(
                        event.metadata_,
                        {
                            "method": method,
                            "route": expected_route,
                            "status_code": response.status_code,
                        },
                    )
                    expected_outcome = (
                        "success"
                        if response.status_code < 400
                        else "denied"
                        if response.status_code in {401, 403}
                        else "failed"
                    )
                    self.assertEqual(event.outcome, expected_outcome, (method, route))
                    self.assertIsNotNone(event.created_at)
                self.assertEqual(len(events), len(operations))
        finally:
            if previous is None:
                del app.state.audit_session_factory
            else:
                app.state.audit_session_factory = previous
