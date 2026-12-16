"""Calendar fixture dates and PostgreSQL ownership/idempotency checks."""

import os
from datetime import UTC, date, datetime
from unittest import IsolatedAsyncioTestCase, skipUnless

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import create_async_engine

from app.database import models as _models  # noqa: F401
from app.database.base import Base
from app.database.seed_demo import seed_connection
from app.database.seed_synthetic_journeys import seed
from app.database.seeding.calendar import verify_uat_calendar
from app.database.seeding.identities import seed_identities
from app.database.seeding.profiles import PROFILES
from app.database.seeding.workflows import (
    calendar_dose_status,
    calendar_dose_times,
    seed_catalogue,
    seed_supplemental_journey,
)

URL = os.getenv("UAT_CALENDAR_TEST_DATABASE_URL")


def test_calendar_times_use_colombo_day_across_utc_boundary():
    assert calendar_dose_times(date(2026, 12, 16)) == [
        datetime(2026, 12, 16, 2, 30, tzinfo=UTC),
        datetime(2026, 12, 17, 2, 30, tzinfo=UTC),
    ]


def test_calendar_status_respects_local_time_and_reference_snapshot():
    day = date(2026, 12, 16)
    instant = calendar_dose_times(day)[0]
    assert calendar_dose_status(instant, day, datetime(2026, 12, 16, 1, tzinfo=UTC)) == "upcoming"
    assert calendar_dose_status(instant, day, instant) == "due"
    assert calendar_dose_status(instant, day, datetime(2026, 12, 16, 3, tzinfo=UTC)) == "unreported"
    assert calendar_dose_status(instant, day, datetime(2026, 12, 17, 1, tzinfo=UTC)) == "unreported"


@skipUnless(URL, "Set UAT_CALENDAR_TEST_DATABASE_URL to a dedicated migrated database")
class UatCalendarPostgresTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine(URL)
        self.addAsyncCleanup(self.engine.dispose)
        self.connection = await self.engine.connect()
        self.addAsyncCleanup(self.connection.close)
        self.transaction = await self.connection.begin()
        self.addAsyncCleanup(self.transaction.rollback)

    async def test_calendar_is_linked_and_replay_does_not_duplicate(self):
        profile = PROFILES["demo"]
        reference = datetime(2026, 12, 16, 12, tzinfo=UTC)
        await seed_connection(self.connection)
        accounts = await seed_identities(self.connection, profile)
        medicines = await seed_catalogue(self.connection, profile)
        patient, doctor = accounts["patient"][0], accounts["doctor"][0]
        for _ in range(2):
            await seed(self.connection, reference, patient, doctor, scenario="demo:0000")
            await seed_supplemental_journey(
                self.connection,
                profile,
                "demo:0000",
                patient,
                doctor,
                reference,
                medicines,
                calendar_reference=reference.date(),
            )
            checks = await verify_uat_calendar(
                self.connection, profile, [patient], reference.date()
            )
            self.assertTrue(all(check["passed"] for check in checks), checks)
        tables = Base.metadata.tables
        schedules = tables["medication_schedules"]
        occurrences = tables["dose_occurrences"]
        from app.database.seeding.identifiers import seed_id

        schedule_id = seed_id("demo", "uat-calendar-schedule", "demo:0000")
        count = await self.connection.scalar(
            select(func.count())
            .select_from(occurrences)
            .join(schedules, occurrences.c.schedule_id == schedules.c.id)
            .where(schedules.c.id == schedule_id)
        )
        self.assertEqual(count, 2)
        bad = await verify_uat_calendar(self.connection, profile, ["missing-uid"], reference.date())
        self.assertTrue(all(not check["passed"] for check in bad))
