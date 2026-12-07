"""PostgreSQL checks for synthetic laboratory report identities and upload history."""

import os
from datetime import UTC, datetime
from unittest import IsolatedAsyncioTestCase, skipUnless

from sqlalchemy import select
from sqlalchemy.ext.asyncio import create_async_engine

from app.database import models as _models  # noqa: F401
from app.database.base import Base
from app.database.seed_demo import seed_connection
from app.database.seed_synthetic_journeys import seed
from app.database.seeding.identities import seed_identities
from app.database.seeding.profiles import PROFILES
from app.database.seeding.workflows import seed_catalogue, seed_supplemental_journey

URL = os.getenv("DEMO_SEED_TEST_DATABASE_URL")


@skipUnless(URL, "Set DEMO_SEED_TEST_DATABASE_URL to a dedicated migrated database")
class SeedLabReportPostgresTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine(URL)
        self.addAsyncCleanup(self.engine.dispose)
        self.connection = await self.engine.connect()
        self.addAsyncCleanup(self.connection.close)
        self.transaction = await self.connection.begin()
        self.addAsyncCleanup(self.transaction.rollback)

    async def test_lab_reports_keep_identity_and_request_history_on_rerun(self):
        profile = PROFILES["demo"]
        scenario = "demo:0000"
        reference = datetime.now(UTC)
        await seed_connection(self.connection)
        accounts = await seed_identities(self.connection, profile)
        medicine_ids = await seed_catalogue(self.connection, profile)
        patient_uid = accounts["patient"][0]
        doctor_uid = accounts["doctor"][0]

        await seed(
            self.connection,
            reference,
            patient_uid,
            doctor_uid,
            scenario=scenario,
        )
        await seed_supplemental_journey(
            self.connection,
            profile,
            scenario,
            patient_uid,
            doctor_uid,
            reference,
            medicine_ids,
        )

        tables = Base.metadata.tables
        patient_id = await self.connection.scalar(
            select(tables["users"].c.id).where(tables["users"].c.firebase_uid == patient_uid)
        )
        report_rows = (
            (
                await self.connection.execute(
                    select(tables["reports"])
                    .where(
                        tables["reports"].c.patient_user_id == patient_id,
                        tables["reports"].c.source == "lab_staff",
                    )
                    .order_by(tables["reports"].c.id)
                )
            )
            .mappings()
            .all()
        )
        self.assertEqual(len(report_rows), profile.extra_reports_per_patient)
        self.assertTrue(all(row["laboratory_id"] is not None for row in report_rows))
        identity_ids = {row["report_identity_id"] for row in report_rows}
        request_ids = {row["upload_request_id"] for row in report_rows}
        self.assertEqual(len(identity_ids), len(report_rows))
        self.assertEqual(len(request_ids), len(report_rows))

        identities = (
            (
                await self.connection.execute(
                    select(tables["report_identities"]).where(
                        tables["report_identities"].c.id.in_(identity_ids)
                    )
                )
            )
            .mappings()
            .all()
        )
        self.assertEqual(len(identities), len(report_rows))
        identity_by_id = {row["id"]: row for row in identities}
        self.assertTrue(
            all(
                identity_by_id[row["report_identity_id"]]["initial_upload_request_id"]
                == row["upload_request_id"]
                for row in report_rows
            )
        )

        requests = (
            (
                await self.connection.execute(
                    select(tables["lab_upload_requests"]).where(
                        tables["lab_upload_requests"].c.patient_user_id == patient_id
                    )
                )
            )
            .mappings()
            .all()
        )
        self.assertEqual(
            sorted(row["status"] for row in requests),
            ["expired", "revoked", "used", "used"],
        )
        self.assertTrue(
            all(
                row["used_at"] is not None and len(row["request_token_hash"]) == 64
                for row in requests
                if row["status"] == "used"
            )
        )
        before = sorted(
            (row["id"], row["status"], row["request_token_hash"], row["used_at"])
            for row in requests
        )

        await seed_supplemental_journey(
            self.connection,
            profile,
            scenario,
            patient_uid,
            doctor_uid,
            reference,
            medicine_ids,
        )
        after_rows = (
            (
                await self.connection.execute(
                    select(tables["lab_upload_requests"]).where(
                        tables["lab_upload_requests"].c.patient_user_id == patient_id
                    )
                )
            )
            .mappings()
            .all()
        )
        after = sorted(
            (row["id"], row["status"], row["request_token_hash"], row["used_at"])
            for row in after_rows
        )
        self.assertEqual(after, before)
