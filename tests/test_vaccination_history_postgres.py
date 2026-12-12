
import os
from datetime import UTC, date, datetime, timedelta
from unittest import IsolatedAsyncioTestCase, skipUnless
from unittest.mock import patch
from uuid import UUID, uuid4

from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.core.rate_limits import RateLimitExceeded
from app.database.session import get_session
from app.main import app
from app.modules.consent.models import AccessGrant, GrantCategory
from app.modules.consultations.models import Consultation
from app.modules.identity.auth import get_verified_identity
from app.modules.identity.models import Role, User, UserRole
from app.modules.identity.request_limits import require_authenticated_rate_limit
from app.modules.profiles.models import PatientProfile, ProfessionalProfile
from app.modules.vaccinations.models import Vaccination
from tests.fixtures import approved_doctor_organization

TEST_DATABASE_URL = os.getenv("ML126_TEST_DATABASE_URL")


@skipUnless(
    TEST_DATABASE_URL,
    "Set ML126_TEST_DATABASE_URL to a dedicated migrated test database",
)
class VaccinationHistoryPostgresTests(IsolatedAsyncioTestCase):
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

        self.patient = await self.create_actor("patient")
        self.doctor = await self.create_actor("doctor")

        self.consultation = await self.create_consultation()

        # Cache scalar values before committing. Tests and dependency
        # overrides should not need to reload expired ORM attributes.
        self.patient_id = self.patient.id
        self.patient_uid = self.patient.firebase_uid

        self.doctor_id = self.doctor.id
        self.doctor_uid = self.doctor.firebase_uid

        self.consultation_id = self.consultation.id

        await self.db.commit()

        self.actor = self.doctor

        async def session_override():
            yield self.db

        async def identity_override():
            if self.actor is self.patient:
                return {"uid": self.patient_uid}

            return {"uid": self.doctor_uid}

        overrides = patch.dict(
            app.dependency_overrides,
            {
                get_session: session_override,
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

        self.patient_path = (
            f"/api/v1/patients/{self.patient_id}/vaccinations"
        )

    async def create_actor(self, role_code):
        role = await self.db.scalar(
            select(Role).where(Role.code == role_code)
        )

        if role is None:
            role = Role(code=role_code, label=role_code)
            self.db.add(role)
            await self.db.flush()

        user = User(
            firebase_uid=f"ml126-{uuid4()}",
            display_name="ML126 synthetic user",
            status="active",
        )
        self.db.add(user)
        await self.db.flush()

        self.db.add(
            UserRole(
                user_id=user.id,
                role_id=role.id,
            )
        )

        if role_code == "patient":
            self.db.add(
                PatientProfile(
                    user_id=user.id,
                    date_of_birth=date(1990, 1, 1),
                    sex="female",
                )
            )
        elif role_code == "doctor":
            self.db.add(
                ProfessionalProfile(
                    user_id=user.id,
                    role="doctor",
                    doctor_reference=f"ML126-{uuid4()}",
                    verification_status="approved",
                )
            )

        await self.db.flush()
        return user

    async def create_consultation(self):
        now = datetime.now(UTC)

        organization_id = await approved_doctor_organization(self.db, self.doctor.id)
        grant = AccessGrant(
            organization_id=organization_id,
            patient_user_id=self.patient.id,
            professional_user_id=self.doctor.id,
            allow_consultation=True,
            status="active",
            starts_at=now - timedelta(hours=1),
            expires_at=now + timedelta(hours=1),
        )
        self.db.add(grant)
        await self.db.flush()

        self.db.add(
            GrantCategory(
                grant_id=grant.id,
                category="measurements_vaccinations",
            )
        )

        consultation = Consultation(
            organization_id=organization_id,
            patient_user_id=self.patient.id,
            doctor_user_id=self.doctor.id,
            grant_id=grant.id,
            started_at=now - timedelta(minutes=5),
        )
        self.db.add(consultation)
        await self.db.flush()

        return consultation

    async def create_vaccination_chain(self):
        body = {
            "consultation_id": str(self.consultation_id),
            "vaccine_name": "Tetanus",
            "administered_on": "2026-01-10",
            "dose_details": "Dose 1",
        }

        created = await self.client.post(
            self.patient_path,
            json=body,
        )
        self.assertEqual(created.status_code, 201, created.text)

        original = created.json()
        record_ids = [original["id"]]
        current_id = original["id"]

        for index in (1, 2):
            version_body = body | {
                "vaccine_name": f"Tetanus corrected {index}",
                "reason": f"Synthetic correction {index}",
            }

            response = await self.client.post(
                f"/api/v1/vaccinations/{current_id}/versions",
                headers={
                    "Idempotency-Key": (
                        f"ml126-vaccination-version-{index}"
                    )
                },
                json=version_body,
            )
            self.assertEqual(response.status_code, 201, response.text)

            current_id = response.json()["id"]
            record_ids.append(current_id)

        return record_ids


    async def test_nonempty_vaccination_list_returns_200(self):
        payload = {
            "consultation_id": str(self.consultation_id),
            "vaccine_name": "Tetanus",
            "administered_on": "2026-01-10",
            "dose_details": "Dose 1",
            "next_dose_on": "2027-01-10",
        }

        created = await self.client.post(self.patient_path, json=payload)
        self.assertEqual(created.status_code, 201, created.text)
        record_id = created.json()["id"]

        for actor in (self.doctor, self.patient):
            with self.subTest(actor=actor.firebase_uid):
                self.actor = actor
                response = await self.client.get(self.patient_path)
                self.assertEqual(response.status_code, 200, response.text)

                body = response.json()
                self.assertEqual(body["total"], 1)
                self.assertEqual(body["page"], 1)
                self.assertEqual(body["page_size"], 20)
                self.assertEqual(len(body["items"]), 1)

                item = body["items"][0]
                self.assertEqual(item["id"], record_id)
                self.assertEqual(item["vaccine_name"], "Tetanus")
                self.assertEqual(item["dose_details"], "Dose 1")
                self.assertEqual(item["next_dose_on"], "2027-01-10")
                self.assertEqual(item["source"], "doctor")
                self.assertNotIn("total", item)
                self.assertEqual(response.headers["Cache-Control"], "no-store")

                beyond = await self.client.get(
                    self.patient_path,
                    params={"page": 2, "page_size": 1},
                )
                self.assertEqual(beyond.status_code, 200, beyond.text)
                self.assertEqual(beyond.json()["items"], [])
                self.assertEqual(beyond.json()["total"], 1)

    async def test_date_filters_use_created_at_with_inclusive_exclusive_bounds(self):
        start = datetime(2026, 6, 1, tzinfo=UTC)
        end = start + timedelta(days=1)
        times = [start - timedelta(seconds=1), start, end - timedelta(seconds=1), end]
        record_ids = []

        for index, created_at in enumerate(times):
            response = await self.client.post(
                self.patient_path,
                json={
                    "consultation_id": str(self.consultation_id),
                    "vaccine_name": f"Boundary vaccine {index}",
                    "administered_on": "2025-01-10",
                },
            )
            self.assertEqual(response.status_code, 201, response.text)
            record_id = UUID(response.json()["id"])
            record_ids.append(record_id)
            await self.db.execute(
                Vaccination.__table__.update()
                .where(Vaccination.id == record_id)
                .values(created_at=created_at)
            )
            await self.db.commit()

        expected_ids = sorted(record_ids[1:3], reverse=True)
        for actor in (self.doctor, self.patient):
            self.actor = actor
            for offset in (False, True):
                with self.subTest(actor=actor.firebase_uid, offset=offset):
                    window = (
                        {"from": "2026-06-01T05:30:00+05:30", "to": "2026-06-02T05:30:00+05:30"}
                        if offset
                        else {"from": start.isoformat(), "to": end.isoformat()}
                    )
                    actual_ids = []
                    for page in (1, 2):
                        response = await self.client.get(
                            self.patient_path,
                            params=window | {"page": page, "page_size": 1},
                        )
                        self.assertEqual(response.status_code, 200, response.text)
                        body = response.json()
                        self.assertEqual(body["total"], 2)
                        self.assertEqual(len(body["items"]), 1)
                        item = body["items"][0]
                        self.assertEqual(item["administered_on"], "2025-01-10")
                        actual_ids.append(UUID(item["id"]))
                    self.assertEqual(actual_ids, expected_ids)

    async def test_invalid_vaccination_date_windows_return_422(self):
        windows = [
            {"from": "2026-06-01T00:00:00Z"},
            {"to": "2026-06-02T00:00:00Z"},
            {"from": "2026-06-01T00:00:00Z", "to": "2026-06-01T00:00:00Z"},
            {"from": "2026-06-02T00:00:00Z", "to": "2026-06-01T00:00:00Z"},
            {"from": "2026-06-01T00:00:00", "to": "2026-06-02T00:00:00"},
            {"from": "2026-06-01", "to": "2026-06-02"},
        ]
        for window in windows:
            with self.subTest(window=window):
                response = await self.client.get(self.patient_path, params=window)
                self.assertEqual(response.status_code, 422, response.text)
                self.assertEqual(response.json()["code"], "VALIDATION_ERROR")


    async def test_history_pages_return_newest_version_first(self):
        record_ids = await self.create_vaccination_chain()

        # Give each version a deterministic creation time. This ensures
        # the newest correction must appear on page 1, not the root record.
        base_time = datetime(2026, 1, 1, tzinfo=UTC)

        for index, record_id in enumerate(record_ids):
            row = await self.db.get(Vaccination, UUID(record_id))
            self.assertIsNotNone(row)
            row.created_at = base_time + timedelta(days=index)

        await self.db.commit()

        history_path = (
            f"/api/v1/vaccinations/{record_ids[0]}/history"
        )

        page_items = []

        for page in (1, 2, 3):
            response = await self.client.get(
                history_path,
                params={
                    "page": page,
                    "page_size": 1,
                },
            )
            self.assertEqual(response.status_code, 200, response.text)

            body = response.json()
            self.assertEqual(
                (body["page"], body["page_size"], body["total"]),
                (page, 1, 3),
            )
            self.assertEqual(len(body["items"]), 1)
            self.assertEqual(
                response.headers["Cache-Control"],
                "no-store",
            )

            page_items.extend(body["items"])

        expected_ids = list(reversed(record_ids))

        self.assertEqual(
            [item["id"] for item in page_items],
            expected_ids,
        )

        self.assertEqual(
            [item["vaccine_name"] for item in page_items],
            [
                "Tetanus corrected 2",
                "Tetanus corrected 1",
                "Tetanus",
            ],
        )

        # History requested through the newest descendant must still
        # return the complete lineage in the same newest-first order.
        descendant = await self.client.get(
            f"/api/v1/vaccinations/{record_ids[-1]}/history",
            params={"page_size": 3},
        )
        self.assertEqual(descendant.status_code, 200, descendant.text)
        self.assertEqual(
            [item["id"] for item in descendant.json()["items"]],
            expected_ids,
        )

        beyond = await self.client.get(
            history_path,
            params={"page": 4, "page_size": 1},
        )
        self.assertEqual(beyond.status_code, 200, beyond.text)
        self.assertEqual(beyond.json()["items"], [])
        self.assertEqual(beyond.json()["total"], 3)

    async def test_empty_and_invalid_history_pagination(self):
        response = await self.client.get(
            f"/api/v1/vaccinations/{uuid4()}/history"
        )

        # A nonexistent record must not expose an empty history.
        self.assertEqual(response.status_code, 404, response.text)

        for params in (
            {"page": 0},
            {"page_size": 0},
            {"page_size": 101},
        ):
            with self.subTest(params=params):
                response = await self.client.get(
                    f"/api/v1/vaccinations/{uuid4()}/history",
                    params=params,
                )
                self.assertEqual(422, response.status_code, response.text)

    async def test_inactive_account_returns_access_denied_envelope(self):
        self.patient.status = "disabled"
        await self.db.commit()
        self.actor = self.patient

        response = await self.client.get(self.patient_path)

        self.assertEqual(response.status_code, 403, response.text)

        body = response.json()
        self.assertEqual(body["code"], "ACCESS_DENIED")
        self.assertEqual(body["field_errors"], {})
        self.assertEqual(
            body["request_id"],
            response.headers["X-Request-ID"],
        )
        self.assertTrue(body["message"])
        self.assertEqual(
            response.headers["Cache-Control"],
            "no-store",
        )

    async def test_unverified_doctor_returns_verification_required_envelope(self):
        profile = await self.db.scalar(
            select(ProfessionalProfile).where(
                ProfessionalProfile.user_id == self.doctor_id
            )
        )
        self.assertIsNotNone(profile)

        profile.verification_status = "pending"
        await self.db.commit()
        self.actor = self.doctor

        response = await self.client.get(self.patient_path)

        self.assertEqual(response.status_code, 403, response.text)

        body = response.json()
        self.assertEqual(body["code"], "VERIFICATION_REQUIRED")
        self.assertEqual(body["field_errors"], {})
        self.assertEqual(
            body["request_id"],
            response.headers["X-Request-ID"],
        )
        self.assertTrue(body["message"])
        self.assertEqual(
            response.headers["Cache-Control"],
            "no-store",
        )

    async def test_rate_limit_returns_limited_envelope_and_retry_after(self):
        async def reject_rate_limit():
            raise RateLimitExceeded(37)

        app.dependency_overrides[
            require_authenticated_rate_limit
        ] = reject_rate_limit

        response = await self.client.get(self.patient_path)

        self.assertEqual(response.status_code, 429, response.text)

        body = response.json()
        self.assertEqual(body["code"], "RATE_LIMITED")
        self.assertEqual(body["field_errors"], {})
        self.assertEqual(
            body["request_id"],
            response.headers["X-Request-ID"],
        )
        self.assertEqual(response.headers["Retry-After"], "37")
        self.assertEqual(
            response.headers["Cache-Control"],
            "no-store",
        )
