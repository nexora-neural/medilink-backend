"""Concurrent ML-153 test; use a disposable DB because audit events are append-only."""

import asyncio
import os
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, skipUnless
from unittest.mock import patch
from uuid import uuid4

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database import models as _models  # noqa: F401
from app.modules.audit.models import AuditEvent
from app.modules.consent.models import AccessGrant, GrantCategory
from app.modules.consultations.models import Consultation
from app.modules.identity.models import Role, User, UserRole
from app.modules.prescriptions import repository, service
from app.modules.prescriptions.core_models import Prescription, PrescriptionReviewStatus
from app.modules.prescriptions.review_models import PrescriptionReview
from app.modules.prescriptions.schemas import PrescriptionReviewInput
from app.modules.profiles.models import PatientProfile, ProfessionalProfile
from tests.fixtures import approved_doctor_organization

URL = os.getenv("ML153_CONCURRENCY_TEST_DATABASE_URL")


@skipUnless(
    URL,
    "Set ML153_CONCURRENCY_TEST_DATABASE_URL to a dedicated migrated PostgreSQL database",
)
class PrescriptionReviewConcurrencyTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine(URL)
        self.addAsyncCleanup(self.engine.dispose)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.sessions() as session:
            self.patient = await self.create_user(session, "patient")
            self.doctor = await self.create_user(session, "doctor")
            now = datetime.now(UTC)
            organization_id = await approved_doctor_organization(session, self.doctor.id)
            grant = AccessGrant(
                patient_user_id=self.patient.id,
                professional_user_id=self.doctor.id,
                organization_id=organization_id,
                allow_consultation=True,
                status="active",
                starts_at=now - timedelta(minutes=10),
                expires_at=now + timedelta(hours=1),
            )
            session.add(grant)
            await session.flush()
            session.add(GrantCategory(grant_id=grant.id, category="prescriptions"))
            consultation = Consultation(
                patient_user_id=self.patient.id,
                doctor_user_id=self.doctor.id,
                organization_id=organization_id,
                grant_id=grant.id,
                started_at=now - timedelta(minutes=5),
            )
            prescription = Prescription(
                patient_user_id=self.patient.id,
                source="patient",
                created_by=self.patient.id,
                status="active",
                issued_at=now - timedelta(days=1),
                review_status=PrescriptionReviewStatus.NOT_REVIEWED,
                version=2,
            )
            session.add_all([consultation, prescription])
            await session.flush()
            self.patient_id = self.patient.id
            self.doctor_id = self.doctor.id
            self.grant_id = grant.id
            self.consultation_id = consultation.id
            self.prescription_id = prescription.id
            await session.commit()

    async def create_user(self, session, code):
        role = await session.scalar(select(Role).where(Role.code == code))
        if role is None:
            role = Role(code=code, label=f"ML-153 concurrency {code} {uuid4()}")
            session.add(role)
            await session.flush()
        user = User(
            firebase_uid=f"ml153-concurrency-{code}-{uuid4()}",
            display_name=f"Synthetic ML-153 concurrency {code}",
            status="active",
        )
        session.add(user)
        await session.flush()
        session.add(UserRole(user_id=user.id, role_id=role.id))
        if code == "patient":
            session.add(
                PatientProfile(
                    user_id=user.id,
                    date_of_birth=date(1990, 1, 1),
                    sex="female",
                )
            )
        else:
            session.add(
                ProfessionalProfile(
                    user_id=user.id,
                    role="doctor",
                    doctor_reference=f"ML153-CONCURRENCY-{uuid4()}",
                    verification_status="approved",
                )
            )
        await session.flush()
        return user

    async def test_concurrent_reviews_append_both_events_and_update_latest_version(self):
        original_lock = repository.lock_prescription
        both_ready = asyncio.Event()
        arrivals = 0

        async def synchronized_lock(*args, **kwargs):
            nonlocal arrivals
            arrivals += 1
            if arrivals == 2:
                both_ready.set()
            await asyncio.wait_for(both_ready.wait(), timeout=10)
            return await original_lock(*args, **kwargs)

        async def review_once(outcome):
            async with self.sessions() as session:
                doctor = await session.get(User, self.doctor_id)
                request = SimpleNamespace(state=SimpleNamespace(request_id=str(uuid4())))
                return await service.review_patient_evidence(
                    session=session,
                    user=doctor,
                    request=request,
                    prescription_id=self.prescription_id,
                    payload=PrescriptionReviewInput(outcome=outcome),
                    idempotency_key=f"ml153-concurrency-{outcome}-{uuid4()}",
                )

        with patch.object(repository, "lock_prescription", synchronized_lock):
            results = await asyncio.wait_for(
                asyncio.gather(
                    review_once("approved"),
                    review_once("needs_clarification"),
                ),
                timeout=20,
            )

        self.assertEqual(
            {result.outcome for result in results},
            {"approved", "needs_clarification"},
        )
        async with self.sessions() as session:
            stored = await session.get(Prescription, self.prescription_id)
            review_count = await session.scalar(
                select(func.count())
                .select_from(PrescriptionReview)
                .where(PrescriptionReview.prescription_id == self.prescription_id)
            )
            audit_count = await session.scalar(
                select(func.count())
                .select_from(AuditEvent)
                .where(
                    AuditEvent.target_id == self.prescription_id,
                    AuditEvent.action == "prescription.evidence.reviewed",
                )
            )
            self.assertEqual(stored.version, 4)
            self.assertIn(
                stored.review_status,
                ("approved", "needs_clarification"),
            )
            self.assertEqual(review_count, 2)
            self.assertEqual(audit_count, 2)
