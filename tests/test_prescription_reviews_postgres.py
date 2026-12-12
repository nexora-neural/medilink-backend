"""ML-153 API and PostgreSQL persistence checks with synthetic identities."""

import os
from datetime import UTC, date, datetime, timedelta
from unittest import IsolatedAsyncioTestCase, skipUnless
from unittest.mock import patch
from uuid import uuid4

from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.database.session import get_session
from app.main import app
from app.modules.audit.models import AuditEvent
from app.modules.consent.models import AccessGrant, GrantCategory
from app.modules.consultations.models import Consultation
from app.modules.identity.auth import get_current_user
from app.modules.identity.models import Role, User, UserRole
from app.modules.identity.request_limits import require_authenticated_rate_limit
from app.modules.prescriptions.core_models import (
    Prescription,
    PrescriptionReviewStatus,
    PrescriptionStatus,
)
from app.modules.prescriptions.review_models import PrescriptionReview
from app.modules.profiles.models import PatientProfile, ProfessionalProfile
from tests.fixtures import approved_doctor_organization

URL = os.getenv("ML153_TEST_DATABASE_URL")


@skipUnless(URL, "Set ML153_TEST_DATABASE_URL to a migrated disposable PostgreSQL database")
class PrescriptionReviewPostgresTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        engine = create_async_engine(URL)
        self.addAsyncCleanup(engine.dispose)
        connection = await engine.connect()
        self.addAsyncCleanup(connection.close)
        transaction = await connection.begin()
        self.addAsyncCleanup(transaction.rollback)
        self.db = AsyncSession(
            bind=connection,
            expire_on_commit=False,
            join_transaction_mode="create_savepoint",
        )
        self.addAsyncCleanup(self.db.close)

        self.patient = await self.create_user("patient")
        self.other_doctor = await self.create_user("doctor")
        self.doctor = await self.create_user("doctor")
        now = datetime.now(UTC)
        organization_id = await approved_doctor_organization(self.db, self.doctor.id)
        self.grant = AccessGrant(
            patient_user_id=self.patient.id,
            professional_user_id=self.doctor.id,
            organization_id=organization_id,
            allow_consultation=True,
            status="active",
            starts_at=now - timedelta(hours=1),
            expires_at=now + timedelta(hours=1),
        )
        self.db.add(self.grant)
        await self.db.flush()
        self.db.add(GrantCategory(grant_id=self.grant.id, category="prescriptions"))
        self.consultation = Consultation(
            patient_user_id=self.patient.id,
            doctor_user_id=self.doctor.id,
            organization_id=organization_id,
            grant_id=self.grant.id,
            started_at=now - timedelta(minutes=10),
        )
        self.db.add(self.consultation)
        self.prescription = Prescription(
            patient_user_id=self.patient.id,
            source="patient",
            created_by=self.patient.id,
            claimed_prescriber="Synthetic source label",
            status=PrescriptionStatus.ACTIVE,
            issued_at=now - timedelta(days=1),
            review_status=PrescriptionReviewStatus.NOT_REVIEWED,
            version=2,
        )
        self.db.add(self.prescription)
        await self.db.flush()
        self.prescription_id = self.prescription.id
        self.patient_id = self.patient.id
        self.doctor_id = self.doctor.id
        await self.db.commit()
        self.actor = self.doctor

        async def session_override():
            try:
                yield self.db
            finally:
                for row in list(self.db.identity_map.values()):
                    await self.db.refresh(row)

        overrides = patch.dict(
            app.dependency_overrides,
            {
                get_session: session_override,
                get_current_user: lambda: self.actor,
                require_authenticated_rate_limit: lambda: None,
            },
        )
        overrides.start()
        self.addCleanup(overrides.stop)
        self.client = AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://test",
        )
        self.addAsyncCleanup(self.client.aclose)
        self.path = f"/api/v1/prescriptions/{self.prescription_id}/reviews"
        self.review_key_sequence = 0

    async def post_review(self, url=None, *, idempotency_key=None, **kwargs):
        self.review_key_sequence += 1
        headers = dict(kwargs.pop("headers", {}))
        headers["Idempotency-Key"] = idempotency_key or (f"ml153-pg-{self.review_key_sequence:08d}")
        return await self.client.post(url or self.path, headers=headers, **kwargs)

    async def create_user(self, role_code):
        role = await self.db.scalar(select(Role).where(Role.code == role_code))
        if role is None:
            role = Role(
                code=role_code,
                label=f"ML-153 synthetic {role_code} {uuid4()}",
            )
            self.db.add(role)
            await self.db.flush()
        user = User(
            firebase_uid=f"ml153-{role_code}-{uuid4()}",
            display_name=f"Synthetic ML-153 {role_code}",
            status="active",
        )
        self.db.add(user)
        await self.db.flush()
        self.db.add(UserRole(user_id=user.id, role_id=role.id))
        if role_code == "patient":
            self.db.add(
                PatientProfile(
                    user_id=user.id,
                    date_of_birth=date(1990, 1, 1),
                    sex="female",
                )
            )
        else:
            self.db.add(
                ProfessionalProfile(
                    user_id=user.id,
                    role="doctor",
                    doctor_reference=f"ml153-{uuid4()}",
                    verification_status="approved",
                )
            )
        await self.db.flush()
        return user

    async def review_rows(self):
        return list(
            (
                await self.db.scalars(
                    select(PrescriptionReview).where(
                        PrescriptionReview.prescription_id == self.prescription_id
                    )
                )
            ).all()
        )

    async def audit_rows(self):
        return list(
            (
                await self.db.scalars(
                    select(AuditEvent).where(
                        AuditEvent.target_id == self.prescription_id,
                        AuditEvent.action == "prescription.evidence.reviewed",
                    )
                )
            ).all()
        )

    async def review_count(self):
        return await self.db.scalar(
            select(func.count())
            .select_from(PrescriptionReview)
            .where(PrescriptionReview.prescription_id == self.prescription_id)
        )

    async def test_review_persists_history_latest_projection_and_minimal_audit(self):
        original = (
            self.prescription.source,
            self.prescription.prescriber_user_id,
            self.prescription.consultation_id,
            self.prescription.claimed_prescriber,
        )
        response = await self.post_review(
            self.path,
            json={"outcome": "approved", "notes": "Synthetic clinical note"},
        )
        self.assertEqual(response.status_code, 201, response.text)
        body = response.json()
        self.assertEqual(body["prescription_id"], str(self.prescription_id))
        self.assertEqual(body["reviewer_user_id"], str(self.doctor_id))
        self.assertEqual(body["outcome"], "approved")
        self.assertEqual(body["notes"], "Synthetic clinical note")
        self.assertTrue(body["reviewed_at"])
        self.assertEqual(response.headers["Cache-Control"], "no-store")

        await self.db.refresh(self.prescription)
        self.assertEqual(self.prescription.review_status, PrescriptionReviewStatus.APPROVED)
        self.assertEqual(self.prescription.reviewed_by, self.doctor_id)
        self.assertEqual(self.prescription.version, 3)
        self.assertEqual(
            (
                self.prescription.source,
                self.prescription.prescriber_user_id,
                self.prescription.consultation_id,
                self.prescription.claimed_prescriber,
            ),
            original,
        )

        reviews = await self.review_rows()
        events = await self.audit_rows()
        self.assertEqual(len(reviews), 1)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].actor_user_id, self.doctor_id)
        self.assertEqual(events[0].metadata_["status"], "approved")
        self.assertNotIn("Synthetic clinical note", str(events[0].metadata_))

    async def test_reviewed_evidence_links_to_a_separate_doctor_draft(self):
        path = f"/api/v1/patients/{self.patient_id}/prescriptions"
        payload = {
            "consultation_id": str(self.consultation.id),
            "evidence_prescription_id": str(self.prescription_id),
            "items": [
                {
                    "medicine_name_snapshot": "Synthetic medicine",
                    "dose_text": "1 tablet",
                    "frequency": "Daily",
                    "is_prn": False,
                }
            ],
        }
        self.assertEqual((await self.client.post(path, json=payload)).status_code, 422)
        result = await self.post_review(json={"outcome": "reviewed"})
        self.assertEqual(result.status_code, 201, result.text)
        result = await self.client.post(path, json=payload)
        self.assertEqual(result.status_code, 201, result.text)
        order = result.json()["prescription"]
        self.assertNotEqual(order["id"], str(self.prescription_id))
        self.assertEqual(order["source"], "doctor")
        self.assertEqual(order["status"], "draft")
        detail = await self.client.get(f"/api/v1/prescriptions/{order['id']}")
        self.assertEqual(detail.status_code, 200, detail.text)
        self.assertEqual(
            detail.json()["prescription"]["evidence_prescription_id"], str(self.prescription_id)
        )
        self.assertEqual(self.prescription.source, "patient")
        self.assertIsNone(self.prescription.prescriber_user_id)

        self.actor = self.patient
        payload["consultation_id"] = None
        result = await self.client.post(path, json=payload)
        self.assertEqual(result.status_code, 403, result.text)

    async def test_doctor_replacement_and_renewal_keep_reviewed_evidence(self):
        review = await self.post_review(json={"outcome": "reviewed"})
        self.assertEqual(review.status_code, 201, review.text)
        evidence_id = str(self.prescription_id)
        today = datetime.now(UTC).date()
        payload = {
            "starts_on": today.isoformat(),
            "ends_on": (today + timedelta(days=5)).isoformat(),
            "consultation_id": str(self.consultation.id),
            "items": [
                {
                    "medicine_name_snapshot": "Synthetic medicine",
                    "dose_text": "1 tablet",
                    "frequency": "Daily",
                    "route": "Oral",
                    "duration_days": 6,
                    "quantity": 6,
                    "quantity_unit": "tablet",
                    "is_prn": False,
                }
            ],
        }
        draft = await self.client.post(
            f"/api/v1/patients/{self.patient_id}/prescriptions",
            json={**payload, "evidence_prescription_id": evidence_id},
        )
        self.assertEqual(draft.status_code, 201, draft.text)
        parent_id = draft.json()["prescription"]["id"]
        prefix = "/api/v1/prescriptions"
        issued = await self.client.post(f"{prefix}/{parent_id}/issue")
        self.assertEqual(issued.status_code, 200, issued.text)

        for operation in ("versions", "renewals"):
            with self.subTest(operation=operation):
                result = await self.client.post(
                    f"{prefix}/{parent_id}/{operation}",
                    json={**payload, "reason": "Synthetic lifecycle change"},
                )
                self.assertEqual(result.status_code, 201, result.text)
                child = result.json()["prescription"]
                self.assertEqual(child["previous_prescription_id"], parent_id)
                self.assertEqual(child["evidence_prescription_id"], evidence_id)
                parent_id = child["id"]
                issued = await self.client.post(f"{prefix}/{parent_id}/issue")
                self.assertEqual(issued.status_code, 200, issued.text)
                detail = await self.client.get(f"{prefix}/{parent_id}")
                self.assertEqual(detail.status_code, 200, detail.text)
                self.assertEqual(
                    detail.json()["prescription"]["evidence_prescription_id"], evidence_id
                )

        evidence = await self.client.get(f"{prefix}/{evidence_id}")
        self.assertEqual(evidence.status_code, 200, evidence.text)
        self.assertEqual(evidence.json()["prescription"]["source"], "patient")
        self.assertEqual(evidence.json()["prescription"]["status"], "active")
        self.assertEqual(len(await self.review_rows()), 1)

    async def test_later_review_appends_history_and_supersedes_projection_only(self):
        first = await self.post_review(self.path, json={"outcome": "approved"})
        second = await self.post_review(
            self.path,
            json={"outcome": "needs_clarification", "notes": "Synthetic follow-up"},
        )
        self.assertEqual((first.status_code, second.status_code), (201, 201))
        await self.db.refresh(self.prescription)
        reviews = await self.review_rows()
        self.assertEqual(len(reviews), 2)
        self.assertEqual(
            self.prescription.review_status,
            PrescriptionReviewStatus.NEEDS_CLARIFICATION,
        )
        self.assertEqual(self.prescription.reviewed_by, self.doctor_id)
        self.assertEqual(self.prescription.version, 4)
        self.assertEqual(len(await self.audit_rows()), 2)

    async def test_same_key_retry_replays_without_duplicate_review_audit_or_version(self):
        key = "ml153-retry-same-01"
        first = await self.post_review(
            json={"outcome": "approved", "notes": "Synthetic retry-safe review"},
            idempotency_key=key,
        )
        retry = await self.post_review(
            json={"outcome": "approved", "notes": "Synthetic retry-safe review"},
            idempotency_key=key,
        )

        self.assertEqual(first.status_code, 201, first.text)
        self.assertEqual(retry.status_code, 201, retry.text)
        self.assertEqual(retry.json(), first.json())
        await self.db.refresh(self.prescription)
        self.assertEqual(await self.review_count(), 1)
        self.assertEqual(len(await self.audit_rows()), 1)
        self.assertEqual(self.prescription.version, 3)

    async def test_same_key_with_different_body_conflicts_without_mutating(self):
        key = "ml153-retry-mismatch-01"
        first = await self.post_review(
            json={"outcome": "approved"},
            idempotency_key=key,
        )
        mismatch = await self.post_review(
            json={"outcome": "needs_clarification"},
            idempotency_key=key,
        )

        self.assertEqual(first.status_code, 201, first.text)
        self.assertEqual(mismatch.status_code, 409, mismatch.text)
        self.assertEqual(mismatch.json()["code"], "IDEMPOTENCY_CONFLICT")
        await self.db.refresh(self.prescription)
        self.assertEqual(await self.review_count(), 1)
        self.assertEqual(len(await self.audit_rows()), 1)
        self.assertEqual(self.prescription.version, 3)

    async def test_unverified_scope_and_inactive_consultation_are_denied(self):
        self.actor = self.other_doctor
        missing_grant = await self.post_review(self.path, json={"outcome": "reviewed"})
        self.assertEqual(missing_grant.status_code, 404)
        self.actor = self.doctor
        self.consultation.ended_at = datetime.now(UTC)
        await self.db.flush()
        ended = await self.post_review(self.path, json={"outcome": "reviewed"})
        self.assertEqual(ended.status_code, 403)
        self.assertEqual(await self.review_count(), 0)

    async def test_missing_and_non_visible_prescriptions_share_not_found_response(self):
        missing = await self.post_review(
            f"/api/v1/prescriptions/{uuid4()}/reviews",
            json={"outcome": "reviewed"},
        )
        self.actor = self.other_doctor
        hidden = await self.post_review(json={"outcome": "reviewed"})

        self.assertEqual(missing.status_code, 404)
        self.assertEqual(hidden.status_code, 404)
        self.assertEqual(missing.json()["code"], "RESOURCE_NOT_FOUND")
        self.assertEqual(hidden.json()["code"], "RESOURCE_NOT_FOUND")
        self.assertEqual(missing.json()["message"], hidden.json()["message"])
        self.assertEqual(await self.review_count(), 0)

    async def test_current_prescriptions_category_and_consultation_permission_are_required(self):
        self.grant.allow_consultation = False
        await self.db.flush()
        no_consult_permission = await self.post_review(
            self.path,
            json={"outcome": "reviewed"},
        )
        self.assertEqual(no_consult_permission.status_code, 403)

        self.grant.allow_consultation = True
        category = await self.db.get(GrantCategory, (self.grant.id, "prescriptions"))
        await self.db.delete(category)
        await self.db.flush()
        no_prescriptions_category = await self.post_review(
            self.path,
            json={"outcome": "reviewed"},
        )
        self.assertEqual(no_prescriptions_category.status_code, 404)
        self.assertEqual(await self.review_count(), 0)

    async def test_revoked_expired_and_unverified_access_is_concealed(self):
        now = datetime.now(UTC)
        self.grant.status = "revoked"
        self.grant.revoked_at = now
        await self.db.flush()
        revoked = await self.post_review(self.path, json={"outcome": "reviewed"})
        self.assertEqual(revoked.status_code, 404)

        self.grant.status = "active"
        self.grant.revoked_at = None
        self.grant.expires_at = now - timedelta(seconds=1)
        await self.db.flush()
        expired = await self.post_review(self.path, json={"outcome": "reviewed"})
        self.assertEqual(expired.status_code, 404)

        self.grant.expires_at = now + timedelta(hours=1)
        profile = await self.db.get(ProfessionalProfile, self.doctor_id)
        profile.verification_status = "suspended"
        await self.db.flush()
        unverified = await self.post_review(self.path, json={"outcome": "reviewed"})
        self.assertEqual(unverified.status_code, 404)
        self.assertEqual(await self.review_count(), 0)

    async def test_body_query_and_state_validation_are_safe(self):
        missing_key = await self.client.post(
            self.path,
            json={"outcome": "reviewed"},
        )
        self.assertEqual(missing_key.status_code, 422)

        invalid_body = await self.post_review(
            self.path,
            json={"outcome": "reviewed", "extra": "forbidden"},
        )
        self.assertEqual(invalid_body.status_code, 422)
        long_notes = await self.post_review(
            self.path,
            json={"outcome": "reviewed", "notes": "x" * 2001},
        )
        self.assertEqual(long_notes.status_code, 422)
        invalid_outcome = await self.post_review(self.path, json={"outcome": "unknown"})
        self.assertEqual(invalid_outcome.status_code, 422)
        explicit_null_notes = await self.post_review(
            self.path,
            json={"outcome": "reviewed", "notes": None},
        )
        self.assertEqual(explicit_null_notes.status_code, 422)
        malformed_json = await self.post_review(
            self.path,
            content=b'{"outcome":',
            headers={"content-type": "application/json"},
        )
        self.assertEqual(malformed_json.status_code, 400)
        query = await self.post_review(f"{self.path}?unexpected=1", json={"outcome": "reviewed"})
        self.assertEqual(query.status_code, 422)

        self.prescription.status = PrescriptionStatus.DRAFT
        self.prescription.issued_at = None
        await self.db.flush()
        conflict = await self.post_review(self.path, json={"outcome": "reviewed"})
        self.assertEqual(conflict.status_code, 409, conflict.text)
        self.assertEqual(await self.review_count(), 0)

    async def test_audit_failure_rolls_back_history_and_latest_projection(self):
        with patch(
            "app.modules.prescriptions.service.append_event",
            side_effect=RuntimeError("synthetic audit failure"),
        ):
            response = await self.post_review(
                self.path,
                json={"outcome": "approved", "notes": "Synthetic note"},
            )

        self.assertEqual(response.status_code, 500)
        await self.db.refresh(self.prescription)
        self.assertEqual(self.prescription.review_status, PrescriptionReviewStatus.NOT_REVIEWED)
        self.assertEqual(self.prescription.version, 2)
        self.assertEqual(await self.review_rows(), [])
        self.assertEqual(await self.audit_rows(), [])
