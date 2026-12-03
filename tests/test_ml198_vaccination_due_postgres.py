"""Known vaccination due dates against a disposable, migrated PostgreSQL database."""

import os
from datetime import UTC, date, datetime, timedelta
from unittest import IsolatedAsyncioTestCase, skipUnless

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.modules.clinical_records.models import RecordSource
from app.modules.notifications.models import Notification
from app.modules.profiles.models import PatientProfile
from app.modules.vaccinations.due_worker import process_due_vaccinations
from app.modules.vaccinations.models import Vaccination, VaccinationStatus
from tests import test_ml155_schedules_postgres as fixtures

URL = os.getenv("ML198_TEST_DATABASE_URL")


@skipUnless(URL, "Set ML198_TEST_DATABASE_URL to a dedicated migrated PostgreSQL database")
class VaccinationDueTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        engine = create_async_engine(URL)
        self.addAsyncCleanup(engine.dispose)
        connection = await engine.connect()
        self.addAsyncCleanup(connection.close)
        outer = await connection.begin()
        self.addAsyncCleanup(outer.rollback)
        self.db = AsyncSession(
            bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint"
        )
        self.addAsyncCleanup(self.db.close)
        self.patient = await fixtures.SchedulePostgresTests.user(self, "patient")
        self.doctor = await fixtures.SchedulePostgresTests.user(self, "doctor")
        # Just after the due date starts in Sri Lanka, while still the previous day in UTC.
        self.now = datetime(2026, 12, 3, 18, 31, tzinfo=UTC)
        self.today = date(2026, 12, 4)

    async def record(self, next_dose_on, *, previous=None, status=VaccinationStatus.ACTIVE):
        record = Vaccination(
            patient_user_id=self.patient.id,
            vaccine_name="Synthetic vaccine",
            administered_on=self.today - timedelta(days=30),
            next_dose_on=next_dose_on,
            recorded_by=self.doctor.id,
            source=RecordSource.DOCTOR,
            supersedes_id=previous.id if previous is not None else None,
            correction_reason="Synthetic correction" if previous is not None else None,
            status=status,
        )
        self.db.add(record)
        await self.db.flush()
        return record

    async def test_only_current_known_dates_notify_once_and_corrections_keep_identity(self):
        original = await self.record(self.today)
        await self.record(self.today - timedelta(days=1))
        await self.record(self.today + timedelta(days=1))
        await self.record(None)
        await self.record(self.today, status=VaccinationStatus.ENTERED_IN_ERROR)
        self.assertEqual(await process_due_vaccinations(self.db, now=self.now), 1)
        await self.db.commit()
        self.assertEqual(await process_due_vaccinations(self.db, now=self.now), 0)

        original.status = VaccinationStatus.SUPERSEDED
        await self.record(self.today, previous=original)
        self.assertEqual(await process_due_vaccinations(self.db, now=self.now), 0)
        notices = (
            await self.db.scalars(
                select(Notification).where(Notification.user_id == self.patient.id)
            )
        ).all()
        self.assertEqual(
            [(row.related_id, row.notification_type) for row in notices],
            [(original.id, "vaccination_due")],
        )

    async def test_preference_and_rolled_back_pass_are_rechecked_on_retry(self):
        await self.record(self.today)
        profile = await self.db.get(PatientProfile, self.patient.id)
        profile.notification_preferences = {"vaccination_in_app": False}
        await self.db.commit()
        self.assertEqual(await process_due_vaccinations(self.db, now=self.now), 0)
        profile.notification_preferences = {"vaccination_in_app": True}
        await self.db.commit()
        self.assertEqual(await process_due_vaccinations(self.db, now=self.now), 1)
        await self.db.rollback()
        self.assertEqual(await process_due_vaccinations(self.db, now=self.now), 1)
        await self.db.commit()
        self.assertEqual(await process_due_vaccinations(self.db, now=self.now), 0)
