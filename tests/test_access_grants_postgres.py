"""ML-65 grant lifecycle tests against an isolated PostgreSQL database."""

import os
from datetime import UTC, date, datetime, timedelta
from unittest import IsolatedAsyncioTestCase, skipUnless
from unittest.mock import patch
from uuid import UUID, uuid4

from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.database.session import get_session
from app.main import app
from app.modules.audit.models import AuditEvent
from app.modules.consent.models import AccessGrant, GrantCategory
from app.modules.consultations.models import Consultation
from app.modules.identity.auth import get_current_user, get_verified_identity
from app.modules.identity.authorization import require_doctor_grant
from app.modules.identity.models import Role, User, UserRole
from app.modules.identity.request_limits import require_authenticated_rate_limit
from app.modules.organizations.models import Organization, OrganizationMembership
from app.modules.profiles.models import PatientProfile, ProfessionalProfile
from tests.fixtures import approved_doctor_organization

TEST_DATABASE_URL = os.getenv("ML65_TEST_DATABASE_URL")


@skipUnless(TEST_DATABASE_URL, "Set ML65_TEST_DATABASE_URL to an isolated migrated database")
class AccessGrantPostgresTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine(TEST_DATABASE_URL)
        self.addAsyncCleanup(self.engine.dispose)
        self.connection = await self.engine.connect()
        self.addAsyncCleanup(self.connection.close)
        self.transaction = await self.connection.begin()
        self.addAsyncCleanup(self.transaction.rollback)
        self.db = AsyncSession(
            bind=self.connection,
            expire_on_commit=False,
            join_transaction_mode="create_savepoint",
        )
        self.addAsyncCleanup(self.db.close)
        self.patient = await self.create_user("patient")
        self.doctor = await self.create_user("doctor")
        await self.db.commit()
        self.actor = self.patient

        async def session_override():
            async with AsyncSession(
                bind=self.connection,
                expire_on_commit=False,
                join_transaction_mode="create_savepoint",
            ) as session:
                yield session

        async def actor_override():
            return self.actor

        async def identity_override():
            return {"uid": self.actor.firebase_uid}

        overrides = patch.dict(
            app.dependency_overrides,
            {
                get_session: session_override,
                get_current_user: actor_override,
                get_verified_identity: identity_override,
                require_authenticated_rate_limit: lambda: None,
            },
        )
        overrides.start()
        self.addCleanup(overrides.stop)
        self.client = AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
        )
        self.addAsyncCleanup(self.client.aclose)

    async def create_user(self, code):
        role = await self.db.scalar(select(Role).where(Role.code == code))
        if role is None:
            role = Role(code=code, label=code)
            self.db.add(role)
            await self.db.flush()
        user = User(
            firebase_uid=f"ml65-{uuid4()}",
            display_name=f"ML-65 synthetic {code}",
            status="active",
        )
        self.db.add(user)
        await self.db.flush()
        self.db.add(UserRole(user_id=user.id, role_id=role.id))
        if code == "patient":
            self.db.add(
                PatientProfile(user_id=user.id, date_of_birth=date(1990, 1, 1), sex="female")
            )
        else:
            self.doctor_reference = f"ml65-{uuid4()}"
            self.db.add(
                ProfessionalProfile(
                    user_id=user.id,
                    role="doctor",
                    doctor_reference=self.doctor_reference,
                    verification_status="approved",
                )
            )
        await self.db.flush()
        return user

    async def test_create_refresh_and_revoke_persist_grant_and_audit(self):
        organization_id = await approved_doctor_organization(self.db, self.doctor.id)
        await self.db.commit()
        response = await self.client.post(
            "/api/v1/access-grants",
            json={
                "doctor_reference": self.doctor_reference,
                "organization_id": str(organization_id),
                "categories": ["prescriptions", "reports"],
                "duration_hours": 168,
                "allow_consultation": True,
            },
        )
        self.assertEqual(response.status_code, 201, response.text)
        created = response.json()
        grant_id = UUID(created["grant"]["id"])
        self.assertEqual(created["categories"], ["prescriptions", "reports"])
        starts_at = datetime.fromisoformat(created["grant"]["starts_at"])
        expires_at = datetime.fromisoformat(created["grant"]["expires_at"])
        self.assertEqual(expires_at - starts_at, timedelta(days=7))
        self.assertTrue(created["grant"]["allow_consultation"])

        # A separate request session reloads the persisted grant, as a page refresh does.
        listing = await self.client.get("/api/v1/me/access-grants?page=1&page_size=100")
        self.assertEqual(listing.status_code, 200, listing.text)
        self.assertEqual(listing.json()["total"], 1)
        self.assertEqual(
            listing.json()["items"][0]["doctor_display_name"], "ML-65 synthetic doctor"
        )
        self.assertEqual(listing.json()["items"][0]["grant"]["id"], str(grant_id))
        self.assertEqual(
            listing.json()["items"][0]["categories"], ["prescriptions", "reports"]
        )

        persisted = await self.db.get(AccessGrant, grant_id)
        self.assertEqual(persisted.patient_user_id, self.patient.id)
        self.assertEqual(persisted.professional_user_id, self.doctor.id)
        self.assertEqual(persisted.organization_id, organization_id)
        categories = list(
            await self.db.scalars(
                select(GrantCategory.category).where(GrantCategory.grant_id == grant_id)
            )
        )
        self.assertEqual(sorted(categories), ["prescriptions", "reports"])

        revoked = await self.client.post(
            f"/api/v1/access-grants/{grant_id}/revoke",
            json={"reason": "Patient requested revocation"},
        )
        self.assertEqual(revoked.status_code, 201, revoked.text)
        self.assertEqual(revoked.json()["grant"]["status"], "revoked")
        self.assertEqual(revoked.json()["categories"], ["prescriptions", "reports"])

        refreshed = await self.client.get("/api/v1/me/access-grants")
        self.assertEqual(refreshed.status_code, 200, refreshed.text)
        self.assertEqual(refreshed.json()["items"][0]["grant"]["status"], "revoked")
        self.assertEqual(
            refreshed.json()["items"][0]["doctor_display_name"], "ML-65 synthetic doctor"
        )
        persisted = await self.db.get(AccessGrant, grant_id)
        await self.db.refresh(persisted)
        self.assertEqual(persisted.status, "revoked")
        self.assertIsNotNone(persisted.revoked_at)
        self.assertEqual(persisted.revocation_reason, "Patient requested revocation")

        events = list(
            await self.db.scalars(
                select(AuditEvent)
                .where(AuditEvent.target_id == grant_id)
                .order_by(AuditEvent.action)
            )
        )
        self.assertEqual(
            {event.action for event in events},
            {"access_grant.created", "access_grant.revoked"},
        )
        self.assertTrue(all(event.actor_user_id == self.patient.id for event in events))


    async def test_ml296_grant_requires_approved_active_organization(self):
        payload = {
            "doctor_reference": self.doctor_reference,
            "categories": ["prescriptions"],
            "allow_consultation": False,
        }
        organization = Organization(name="Synthetic ML-296 clinic", type="clinic", status="active")
        self.db.add(organization)
        await self.db.flush()
        await self.db.commit()

        for context in ({}, {"organization_id": None}, {"organization_id": str(organization.id)}):
            with self.subTest(context=context):
                response = await self.client.post("/api/v1/access-grants", json=payload | context)
                self.assertEqual(response.status_code, 403, response.text)

        membership = OrganizationMembership(
            organization_id=organization.id, user_id=self.doctor.id, role="doctor",
            status="pending",
        )
        self.db.add(membership)
        await self.db.commit()
        payload["organization_id"] = str(organization.id)
        response = await self.client.post("/api/v1/access-grants", json=payload)
        self.assertEqual(response.status_code, 403, response.text)
        membership.status = "approved"
        organization.status = "suspended"
        await self.db.commit()
        response = await self.client.post("/api/v1/access-grants", json=payload)
        self.assertEqual(response.status_code, 403, response.text)

        self.assertIsNone(await self.db.scalar(
            select(AccessGrant.id).where(AccessGrant.patient_user_id == self.patient.id)
        ))
        self.assertIsNone(await self.db.scalar(
            select(AuditEvent.id).where(
                AuditEvent.actor_user_id == self.patient.id,
                AuditEvent.action == "access_grant.created",
            )
        ))
        organization.status = "active"
        await self.db.commit()
        response = await self.client.post("/api/v1/access-grants", json=payload)
        self.assertEqual(response.status_code, 201, response.text)
        await require_doctor_grant(
            self.db, self.doctor, self.patient.id, organization.id, "prescriptions"
        )
        membership.status = "suspended"
        await self.db.commit()
        with self.assertRaises(HTTPException) as raised:
            await require_doctor_grant(
                self.db, self.doctor, self.patient.id, organization.id, "prescriptions"
            )
        self.assertEqual(raised.exception.status_code, 403)

    async def test_ml296_legacy_grant_denies_doctor_but_patient_can_revoke(self):
        now = datetime.now(UTC)
        grant = AccessGrant(
            patient_user_id=self.patient.id, professional_user_id=self.doctor.id,
            organization_id=None, status="active", allow_consultation=True,
            starts_at=now - timedelta(hours=1), expires_at=now + timedelta(hours=1),
        )
        self.db.add(grant)
        await self.db.flush()
        categories = [
            "history_allergies", "prescriptions", "reports",
            "measurements_vaccinations", "medication_logs",
        ]
        self.db.add_all([GrantCategory(grant_id=grant.id, category=c) for c in categories])
        consultation = Consultation(
            patient_user_id=self.patient.id, doctor_user_id=self.doctor.id,
            grant_id=grant.id, started_at=now - timedelta(minutes=5),
        )
        self.db.add(consultation)
        await self.db.commit()
        for category in categories:
            for clinical_write in (False, True):
                with self.subTest(category=category, clinical_write=clinical_write):
                    with self.assertRaises(HTTPException) as raised:
                        await require_doctor_grant(
                            self.db, self.doctor, self.patient.id, None, category,
                            clinical_write=clinical_write,
                        )
                    self.assertEqual(raised.exception.status_code, 403)

        self.actor = self.doctor
        for suffix in ("prescriptions", "clinical-records", "measurements", "vaccinations",
                       "medication-schedules", "dose-occurrences"):
            response = await self.client.get(f"/api/v1/patients/{self.patient.id}/{suffix}")
            expected_status = 403 if suffix == "prescriptions" else 404
            self.assertEqual(response.status_code, expected_status, (suffix, response.text))
        fhir = await self.client.get(f"/fhir/r4/Patient/{self.patient.id}")
        self.assertEqual(fhir.status_code, 404, fhir.text)
        queue = await self.client.get("/api/v1/me/patient-queue")
        self.assertEqual(queue.status_code, 200, queue.text)
        self.assertEqual(queue.json()["items"], [])
        history = await self.client.get(f"/api/v1/patients/{self.patient.id}/consultations")
        self.assertEqual(history.status_code, 200, history.text)
        self.assertEqual(history.json()["items"], [])
        response = await self.client.post("/api/v1/consultations", json={"grant_id": str(grant.id)})
        self.assertEqual(response.status_code, 403, response.text)

        ended = await self.client.post(
            f"/api/v1/consultations/{consultation.id}/end", json={"summary": "Denied"}
        )
        self.assertEqual(ended.status_code, 403, ended.text)

        # A membership elsewhere does not retroactively authorize old consent.
        await approved_doctor_organization(self.db, self.doctor.id)
        await self.db.commit()
        with self.assertRaises(HTTPException) as raised:
            await require_doctor_grant(self.db, self.doctor, self.patient.id, None, "prescriptions")
        self.assertEqual(raised.exception.status_code, 403)

        self.actor = self.patient
        listing = await self.client.get("/api/v1/me/access-grants")
        self.assertEqual(listing.status_code, 200, listing.text)
        self.assertEqual(listing.json()["items"][0]["grant"]["id"], str(grant.id))
        revoked = await self.client.post(
            f"/api/v1/access-grants/{grant.id}/revoke", json={"reason": "Synthetic withdrawal"}
        )
        self.assertEqual(revoked.status_code, 201, revoked.text)
