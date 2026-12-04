"""Known vaccination due dates against a disposable, migrated PostgreSQL database."""

import asyncio
import os
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, skipUnless
from unittest.mock import patch

from celery.exceptions import Retry
from sqlalchemy import DateTime, literal, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.modules.clinical_records.models import RecordSource
from app.modules.notifications.models import Notification
from app.modules.profiles.models import PatientProfile
from app.modules.vaccinations.due_worker import process_due_vaccination_batch
from app.modules.vaccinations.models import Vaccination, VaccinationStatus
from app.workers import reminders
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
        self.sessions = async_sessionmaker(
            bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint"
        )
        self.db = self.sessions()
        self.addAsyncCleanup(self.db.close)
        self.patient = await fixtures.SchedulePostgresTests.user(self, "patient")
        self.doctor = await fixtures.SchedulePostgresTests.user(self, "doctor")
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
        self.assertEqual(await process_due_vaccination_batch(self.db, due_on=self.today), 1)
        await self.db.commit()
        self.assertEqual(await process_due_vaccination_batch(self.db, due_on=self.today), 0)

        original.status = VaccinationStatus.SUPERSEDED
        await self.record(self.today, previous=original)
        self.assertEqual(await process_due_vaccination_batch(self.db, due_on=self.today), 0)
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
        self.assertEqual(await process_due_vaccination_batch(self.db, due_on=self.today), 0)
        profile.notification_preferences = {"vaccination_in_app": True}
        await self.db.commit()
        self.assertEqual(await process_due_vaccination_batch(self.db, due_on=self.today), 1)
        await self.db.rollback()
        self.assertEqual(await process_due_vaccination_batch(self.db, due_on=self.today), 1)
        await self.db.commit()
        self.assertEqual(await process_due_vaccination_batch(self.db, due_on=self.today), 0)

    async def test_backlog_drains_across_colombo_midnight(self):
        tomorrow = self.today + timedelta(days=1)
        due_ids = {(await self.record(self.today)).id for _ in range(101)}
        next_day_id = (await self.record(tomorrow)).id
        await self.db.commit()

        before_midnight = datetime(2026, 12, 4, 18, 29, 59, tzinfo=UTC)
        after_midnight = before_midnight + timedelta(seconds=2)
        # Any new read of the database clock occurs on the next local day.
        with (
            patch.object(reminders, "async_session", self.sessions),
            patch(
                "app.modules.vaccinations.due_worker.func.clock_timestamp",
                side_effect=[
                    literal(instant, type_=DateTime(timezone=True))
                    for instant in (before_midnight, after_midnight)
                ],
            ) as clock,
        ):
            await reminders._process_vaccinations({})
            self.assertEqual(clock.call_count, 1)
            ids_query = select(Notification.related_id).where(
                Notification.user_id == self.patient.id
            )
            async with self.sessions() as session:
                self.assertCountEqual(await session.scalars(ids_query), due_ids)

            # The next scheduled run handles the new local day independently.
            await reminders._process_vaccinations({})
            async with self.sessions() as session:
                self.assertCountEqual(await session.scalars(ids_query), due_ids | {next_day_id})

    async def test_retry_after_colombo_midnight_completes_original_due_date(self):
        due_ids = {(await self.record(self.today)).id for _ in range(101)}
        next_day_id = (await self.record(self.today + timedelta(days=1))).id
        await self.db.commit()

        now = datetime(2026, 12, 4, 18, 29, 58, tzinfo=UTC)
        batches = 0

        async def fail_second_batch(session, **kwargs):
            nonlocal batches
            batches += 1
            selected = await process_due_vaccination_batch(session, **kwargs)
            if batches == 2:
                raise OperationalError(None, None, OSError("synthetic transient failure"))
            return selected

        ids_query = select(Notification.related_id).where(Notification.user_id == self.patient.id)
        loop = asyncio.get_running_loop()
        # Run Celery's synchronous task and retry entry points while keeping the
        # test's PostgreSQL connection on the loop where it was opened.
        task_runner = SimpleNamespace(
            run=lambda coroutine: asyncio.run_coroutine_threadsafe(coroutine, loop).result()
        )
        with (
            patch.object(reminders, "async_session", self.sessions),
            patch.object(reminders, "asyncio", task_runner),
            patch(
                "app.modules.vaccinations.due_worker.func.clock_timestamp",
                side_effect=lambda: literal(now, type_=DateTime(timezone=True)),
            ) as clock,
            patch(
                "app.modules.vaccinations.due_worker.process_due_vaccination_batch",
                side_effect=fail_second_batch,
            ),
        ):
            with self.assertRaises(Retry) as retry:
                await asyncio.to_thread(reminders.process_vaccinations.apply, throw=True)
            async with self.sessions() as session:
                committed = list(await session.scalars(ids_query))
            self.assertEqual(len(committed), 100)
            self.assertEqual(len(set(committed)), 100)
            self.assertLess(set(committed), due_ids)

            now += timedelta(seconds=12)
            retry_signature = retry.exception.sig
            self.assertEqual(retry_signature.kwargs, {"due_on": self.today.isoformat()})
            await asyncio.to_thread(retry_signature.apply, throw=True)

            self.assertEqual(clock.call_count, 1)
            async with self.sessions() as session:
                finished = list(await session.scalars(ids_query))
            self.assertCountEqual(finished, due_ids)
            self.assertNotIn(next_day_id, finished)
