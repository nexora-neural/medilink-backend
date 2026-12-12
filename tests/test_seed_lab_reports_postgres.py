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
        grants = tables["access_grants"]
        consultations = tables["consultations"]
        memberships = tables["organization_memberships"]
        organizations = tables["organizations"]
        granted_organizations = set(await self.connection.scalars(
            select(grants.c.organization_id).where(grants.c.patient_user_id == patient_id)
        ))
        self.assertNotIn(None, granted_organizations)
        self.assertEqual(len(granted_organizations), 1)
        approved_organizations = set(await self.connection.scalars(
            select(organizations.c.id)
            .join(memberships, memberships.c.organization_id == organizations.c.id)
            .join(grants, grants.c.professional_user_id == memberships.c.user_id)
            .where(
                grants.c.patient_user_id == patient_id,
                grants.c.organization_id == organizations.c.id,
                memberships.c.role == "doctor",
                memberships.c.status == "approved",
                organizations.c.status == "active",
            )
        ))
        self.assertEqual(granted_organizations, approved_organizations)
        consultation_organizations = set(await self.connection.scalars(
            select(consultations.c.organization_id).where(
                consultations.c.patient_user_id == patient_id
            )
        ))
        self.assertEqual(consultation_organizations, granted_organizations)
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

    @skipUnless(
        os.getenv("SHARED_SEED_TEST_DATABASE_URL"),
        "Set SHARED_SEED_TEST_DATABASE_URL to a fresh migrated database",
    )
    async def test_shared_account_states_and_organizations_remain_consistent(self):
        engine = create_async_engine(os.environ["SHARED_SEED_TEST_DATABASE_URL"])
        self.addAsyncCleanup(engine.dispose)
        self.connection = await engine.connect()
        self.addAsyncCleanup(self.connection.close)
        transaction = await self.connection.begin()
        self.addAsyncCleanup(transaction.rollback)

        from app.database.seeding.test_accounts import (
            ACCOUNTS,
            bind_accounts,
            mapped_uid,
            seed_test_applications,
            verify_test_accounts,
        )

        profile = PROFILES["demo"]
        reference = datetime.now(UTC)
        data = {
            "accounts": {
                a.name: {"email": a.email, "uid": f"test-shared-{a.name}"} for a in ACCOUNTS
            }
        }
        with bind_accounts(data, profile.name):
            await seed_connection(self.connection)
            accounts = await seed_identities(self.connection, profile)
            medicines = await seed_catalogue(self.connection, profile)
            self.assertEqual(medicines, await seed_catalogue(self.connection, profile))
            for index in range(2):
                scenario = f"demo:{index:04d}"
                patient, doctor = accounts["patient"][index], accounts["doctor"][index]
                await seed(self.connection, reference, patient, doctor, scenario=scenario)
                await seed_supplemental_journey(
                    self.connection,
                    profile,
                    scenario,
                    patient,
                    doctor,
                    reference,
                    medicines,
                )
            await seed_test_applications(self.connection, profile.name, reference, None)
            checks = await verify_test_accounts(self.connection, profile.name)
            self.assertEqual(len(checks), 22)
            self.assertTrue(all(check["passed"] for check in checks), checks)
            tables = Base.metadata.tables
            for account in ACCOUNTS:
                if account.verification is None:
                    continue
                user_id = await self.connection.scalar(
                    select(tables["users"].c.id).where(
                        tables["users"].c.firebase_uid
                        == mapped_uid(account.source.format(profile=profile.name))
                    )
                )
                applications = (
                    await self.connection.execute(
                        select(
                            tables["verification_applications"].c.status,
                            tables["verification_applications"].c.submitted_at,
                        )
                        .where(tables["verification_applications"].c.user_id == user_id)
                        .order_by(tables["verification_applications"].c.submitted_at.desc())
                    )
                ).all()
                if account.verification == "not_submitted":
                    self.assertEqual(applications, [], account.name)
                else:
                    self.assertTrue(applications, account.name)
                    self.assertEqual(applications[0].status, account.verification, account.name)

            memberships, organizations = (
                tables[x]
                for x in (
                    "organization_memberships",
                    "organizations",
                )
            )
            rows = (
                await self.connection.execute(
                    select(memberships.c.role, organizations.c.type)
                    .join(organizations, memberships.c.organization_id == organizations.c.id)
                    .where(memberships.c.role.in_(("pharmacist", "lab_staff")))
                )
            ).all()
            self.assertTrue(
                all(
                    kind == ("pharmacy" if role == "pharmacist" else "laboratory")
                    for role, kind in rows
                )
            )
