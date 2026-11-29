"""ML-72 concurrent correction-request coverage on a disposable PostgreSQL DB."""

import asyncio
import os
from datetime import UTC, date, datetime, timedelta
from unittest import IsolatedAsyncioTestCase, skipUnless
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.database import models as _models  # noqa: F401
from app.modules.audit.models import AuditEvent
from app.modules.clinical_records import service
from app.modules.clinical_records.models import RecordCorrectionsModel
from app.modules.clinical_records.schemas import ClinicalInput, ReasonInput, RecordCorrectionsRead
from app.modules.consent.models import AccessGrant, GrantCategory
from app.modules.consultations.models import Consultation
from app.modules.identity.models import Role, User, UserRole
from app.modules.profiles.models import PatientProfile, ProfessionalProfile

DATABASE_URL = os.getenv("ML72_CONCURRENCY_DATABASE_URL")


@skipUnless(DATABASE_URL, "Set ML72_CONCURRENCY_DATABASE_URL to a separate migrated test DB")
class ClinicalCorrectionConcurrencyTests(IsolatedAsyncioTestCase):
    async def test_only_one_concurrent_open_correction_request_is_created(self):
        engine = create_async_engine(DATABASE_URL)
        self.addAsyncCleanup(engine.dispose)

        async with AsyncSession(engine, expire_on_commit=False) as db:
            patient_role = await self.role(db, "patient")
            doctor_role = await self.role(db, "doctor")
            patient = User(
                firebase_uid=f"ml72-race-{uuid4()}",
                display_name="ML72 synthetic patient",
                status="active",
            )
            doctor = User(
                firebase_uid=f"ml72-race-{uuid4()}",
                display_name="ML72 synthetic doctor",
                status="active",
            )
            db.add_all((patient, doctor))
            await db.flush()
            db.add_all(
                (
                    UserRole(user_id=patient.id, role_id=patient_role.id),
                    UserRole(user_id=doctor.id, role_id=doctor_role.id),
                    PatientProfile(
                        user_id=patient.id,
                        date_of_birth=date(1990, 1, 1),
                        sex="female",
                    ),
                    ProfessionalProfile(
                        user_id=doctor.id,
                        role="doctor",
                        doctor_reference=f"ml72-race-{uuid4()}",
                        verification_status="approved",
                    ),
                )
            )
            await db.flush()
            now = datetime.now(UTC)
            grant = AccessGrant(
                patient_user_id=patient.id,
                professional_user_id=doctor.id,
                allow_consultation=True,
                status="active",
                starts_at=now - timedelta(hours=1),
                expires_at=now + timedelta(hours=1),
            )
            db.add(grant)
            await db.flush()
            db.add(GrantCategory(grant_id=grant.id, category="history_allergies"))
            consultation = Consultation(
                patient_user_id=patient.id,
                doctor_user_id=doctor.id,
                grant_id=grant.id,
                started_at=now - timedelta(minutes=5),
            )
            db.add(consultation)
            await db.commit()

            record = await service.create_record(
                db,
                doctor,
                patient.id,
                ClinicalInput(
                    type="condition",
                    title="Concurrent synthetic record",
                    description="Disposable race fixture",
                    recorded_at=now,
                    consultation_id=consultation.id,
                ),
                "ml72-concurrent-record",
            )
            record_id = record.id

        async def submit(key, started=None):
            if started is not None:
                started.set()
            async with AsyncSession(engine, expire_on_commit=False) as db:
                try:
                    return await service.create_correction_request(
                        db,
                        patient,
                        record_id,
                        ReasonInput(reason="Concurrent synthetic correction request"),
                        key,
                        f"request-{key}",
                        {"reason": "Concurrent synthetic correction request"},
                    )
                except HTTPException as error:
                    return error

        first_entered_audit = asyncio.Event()
        second_started = asyncio.Event()
        release_first = asyncio.Event()
        append_event = service.append_event

        async def hold_first_audit(*args, **kwargs):
            if kwargs.get("action") == "clinical_record.correction_requested" and not (
                first_entered_audit.is_set()
            ):
                first_entered_audit.set()
                await asyncio.wait_for(release_first.wait(), 5)
            return await append_event(*args, **kwargs)

        first_task = second_task = None
        try:
            with patch.object(service, "append_event", side_effect=hold_first_audit):
                first_task = asyncio.create_task(submit("ml72-race-first"))
                await asyncio.wait_for(first_entered_audit.wait(), 5)
                second_task = asyncio.create_task(
                    submit("ml72-race-second", started=second_started)
                )
                await asyncio.wait_for(second_started.wait(), 5)
                with self.assertRaises(TimeoutError):
                    await asyncio.wait_for(asyncio.shield(second_task), 0.15)
                release_first.set()
                first_result, second_result = await asyncio.wait_for(
                    asyncio.gather(first_task, second_task), 5
                )
        finally:
            release_first.set()
            for task in (first_task, second_task):
                if task is not None and not task.done():
                    task.cancel()
            await asyncio.gather(
                *(task for task in (first_task, second_task) if task is not None),
                return_exceptions=True,
            )

        results = (first_result, second_result)
        success = [result for result in results if isinstance(result, RecordCorrectionsRead)]
        conflicts = [result for result in results if isinstance(result, HTTPException)]
        self.assertEqual(len(success), 1, results)
        self.assertEqual(len(conflicts), 1, results)
        self.assertEqual(conflicts[0].status_code, 409)
        self.assertEqual(conflicts[0].error_code, "DUPLICATE_CORRECTION_REQUEST")

        async with AsyncSession(engine) as db:
            count = await db.scalar(
                select(func.count())
                .select_from(RecordCorrectionsModel)
                .where(RecordCorrectionsModel.condition_id == record_id)
            )
            audit_count = await db.scalar(
                select(func.count())
                .select_from(AuditEvent)
                .where(
                    AuditEvent.action == "clinical_record.correction_requested",
                    AuditEvent.target_id == success[0].id,
                )
            )
        self.assertEqual(count, 1)
        self.assertEqual(audit_count, 1)

    @staticmethod
    async def role(db: AsyncSession, code: str):
        role = await db.scalar(select(Role).where(Role.code == code))
        if role is None:
            role = Role(code=code, label=code)
            db.add(role)
            await db.flush()
        return role
