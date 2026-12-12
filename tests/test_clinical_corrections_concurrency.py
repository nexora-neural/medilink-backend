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
from app.modules.clinical_records import repository, service
from app.modules.clinical_records.models import RecordCorrectionsModel
from app.modules.clinical_records.schemas import (
    ClinicalInput,
    CorrectionDecision,
    ReasonInput,
    RecordCorrectionsRead,
)
from app.modules.consent.models import AccessGrant, GrantCategory
from app.modules.consultations.models import Consultation
from app.modules.identity.models import Role, User, UserRole
from app.modules.profiles.models import PatientProfile, ProfessionalProfile
from tests.fixtures import approved_doctor_organization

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
            organization_id = await approved_doctor_organization(db, doctor.id)
            grant = AccessGrant(
                organization_id=organization_id,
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
                organization_id=organization_id,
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

    async def test_only_one_concurrent_correction_decision_is_committed(self):
        engine = create_async_engine(DATABASE_URL)
        self.addAsyncCleanup(engine.dispose)

        async with AsyncSession(engine, expire_on_commit=False) as db:
            patient_role = await self.role(db, "patient")
            doctor_role = await self.role(db, "doctor")
            patient = User(
                firebase_uid=f"ml72-decision-race-{uuid4()}",
                display_name="ML72 synthetic patient",
                status="active",
            )
            doctor = User(
                firebase_uid=f"ml72-decision-race-{uuid4()}",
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
                        doctor_reference=f"ml72-decision-race-{uuid4()}",
                        verification_status="approved",
                    ),
                )
            )
            await db.flush()
            now = datetime.now(UTC)
            organization_id = await approved_doctor_organization(db, doctor.id)
            grant = AccessGrant(
                organization_id=organization_id,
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
                organization_id=organization_id,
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
                    title="Concurrent decision synthetic record",
                    description="Disposable race fixture",
                    recorded_at=now,
                    consultation_id=consultation.id,
                ),
                "ml72-concurrent-decision-record",
            )
            correction = await service.create_correction_request(
                db,
                patient,
                record.id,
                ReasonInput(reason="Concurrent synthetic correction decision"),
                "ml72-concurrent-decision-request",
                "ml72-concurrent-decision-request",
                {"reason": "Concurrent synthetic correction decision"},
            )
            correction_id = correction.id

        async def submit(key, decision):
            async with AsyncSession(engine, expire_on_commit=False) as db:
                try:
                    return await service.decide_correction_request(
                        db,
                        doctor,
                        correction_id,
                        decision,
                        key,
                        f"request-{key}",
                        decision.model_dump(mode="json"),
                    )
                except HTTPException as error:
                    return error

        first_lock_acquired = asyncio.Event()
        second_loaded_request = asyncio.Event()
        release_first = asyncio.Event()
        lock_record = repository.lock_record
        find_correction_request = repository.find_correction_request

        async def hold_first_record_lock(db, record_id):
            row = await lock_record(db, record_id)
            if asyncio.current_task().get_name() == "ml72-first-decision":
                first_lock_acquired.set()
                await asyncio.wait_for(release_first.wait(), 5)
            return row

        async def observe_second_request_load(db, request_id):
            row = await find_correction_request(db, request_id)
            if asyncio.current_task().get_name() == "ml72-second-decision":
                second_loaded_request.set()
            return row

        first_task = second_task = None
        try:
            with (
                patch.object(repository, "lock_record", side_effect=hold_first_record_lock),
                patch.object(
                    repository,
                    "find_correction_request",
                    side_effect=observe_second_request_load,
                ),
            ):
                first_task = asyncio.create_task(
                    submit(
                        "ml72-decision-first",
                        CorrectionDecision(request_status="accepted", reason="Accept synthetic"),
                    ),
                    name="ml72-first-decision",
                )
                await asyncio.wait_for(first_lock_acquired.wait(), 5)
                second_task = asyncio.create_task(
                    submit(
                        "ml72-decision-second",
                        CorrectionDecision(request_status="rejected", reason="Reject synthetic"),
                    ),
                    name="ml72-second-decision",
                )
                await asyncio.wait_for(second_loaded_request.wait(), 5)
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

        self.assertIsInstance(first_result, RecordCorrectionsRead)
        self.assertEqual(first_result.request_status, "accepted")
        self.assertIsInstance(second_result, HTTPException)
        self.assertEqual(second_result.status_code, 409)
        self.assertEqual(second_result.error_code, "INVALID_STATE")

        async with AsyncSession(engine) as db:
            correction_row = await db.get(RecordCorrectionsModel, correction_id)
            audit_count = await db.scalar(
                select(func.count())
                .select_from(AuditEvent)
                .where(
                    AuditEvent.action == "clinical_record.correction_decided",
                    AuditEvent.target_id == correction_id,
                )
            )
        self.assertEqual(correction_row.request_status, "accepted")
        self.assertEqual(audit_count, 1)

    @staticmethod
    async def role(db: AsyncSession, code: str):
        role = await db.scalar(select(Role).where(Role.code == code))
        if role is None:
            role = Role(code=code, label=code)
            db.add(role)
            await db.flush()
        return role
