"""Service-level safeguards for ML-153 review writes."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

from app.modules.identity.auth import AuthenticationError
from app.modules.prescriptions import service
from app.modules.prescriptions.core_models import PrescriptionReviewStatus
from app.modules.prescriptions.schemas import PrescriptionReviewInput


class PrescriptionReviewServiceTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = datetime(2026, 11, 29, 10, 0, tzinfo=UTC)
        self.user = SimpleNamespace(id=uuid4())
        self.patient_id = uuid4()
        self.consultation_id = uuid4()
        self.request = SimpleNamespace(state=SimpleNamespace(request_id="synthetic-ml153"))
        self.prescription = SimpleNamespace(
            id=uuid4(),
            patient_user_id=self.patient_id,
            source="patient",
            status="active",
            issued_at=self.now,
            prescriber_user_id=None,
            consultation_id=None,
            review_status=PrescriptionReviewStatus.NOT_REVIEWED,
            reviewed_by=None,
            reviewed_at=None,
            updated_at=self.now,
            version=2,
        )
        self.session = SimpleNamespace(
            scalar=AsyncMock(return_value=self.now),
            add=Mock(),
            flush=AsyncMock(),
            commit=AsyncMock(),
            rollback=AsyncMock(),
        )

        async def flush_review():
            self.session.add.call_args.args[0].id = uuid4()

        self.session.flush.side_effect = flush_review
        self.lock = self.enterContext(
            patch.object(
                service.repository,
                "lock_prescription",
                AsyncMock(return_value=self.prescription),
            )
        )
        self.consultations = self.enterContext(
            patch.object(
                service,
                "patient_review_consultation_ids",
                AsyncMock(return_value=[self.consultation_id]),
            )
        )
        self.access = self.enterContext(
            patch.object(
                service,
                "require_prescription_access",
                AsyncMock(return_value="doctor"),
            )
        )
        self.audit = self.enterContext(patch.object(service, "append_event", AsyncMock()))

    async def review(self, outcome="approved", notes="Synthetic note"):
        return await service.review_patient_evidence(
            session=self.session,
            user=self.user,
            request=self.request,
            prescription_id=self.prescription.id,
            payload=PrescriptionReviewInput(outcome=outcome, notes=notes),
        )

    async def test_review_appends_history_updates_latest_fields_and_preserves_source(self):
        result = await self.review()

        self.assertEqual(result.prescription_id, self.prescription.id)
        self.assertEqual(result.reviewer_user_id, self.user.id)
        self.assertEqual(result.outcome, "approved")
        self.assertEqual(result.notes, "Synthetic note")
        self.assertEqual(result.reviewed_at, self.now)
        review = self.session.add.call_args.args[0]
        self.assertEqual(review.outcome, "approved")
        self.assertEqual(review.reviewed_at, self.now)
        self.assertEqual(self.prescription.review_status, PrescriptionReviewStatus.APPROVED)
        self.assertEqual(self.prescription.reviewed_by, self.user.id)
        self.assertEqual(self.prescription.reviewed_at, self.now)
        self.assertEqual(self.prescription.version, 3)
        self.assertEqual(self.prescription.source, "patient")
        self.assertIsNone(self.prescription.prescriber_user_id)
        self.assertIsNone(self.prescription.consultation_id)
        self.session.commit.assert_awaited_once()
        self.session.rollback.assert_not_awaited()

        metadata = self.audit.await_args.kwargs["metadata"]
        self.assertEqual(metadata["status"], "approved")
        self.assertNotIn("notes", metadata)

    async def test_review_requires_active_consultation_and_locked_doctor_access(self):
        await self.review()

        self.consultations.assert_awaited_once_with(
            self.session,
            actor_id=self.user.id,
            patient_id=self.patient_id,
        )
        self.access.assert_awaited_once_with(
            self.session,
            user=self.user,
            request=self.request,
            patient_id=self.patient_id,
            consultation_id=self.consultation_id,
            clinical_write=True,
        )

    async def test_missing_active_consultation_denies_without_writing(self):
        self.consultations.return_value = []

        with self.assertRaises(AuthenticationError) as raised:
            await self.review()

        self.assertEqual(raised.exception.status_code, 403)
        self.access.assert_not_awaited()
        self.session.add.assert_not_called()
        self.session.commit.assert_not_awaited()
        self.session.rollback.assert_awaited_once()

    async def test_non_patient_or_unconfirmed_state_conflicts_after_authorization(self):
        self.prescription.source = "doctor"

        with self.assertRaises(AuthenticationError) as raised:
            await self.review()

        self.assertEqual(raised.exception.status_code, 409)
        self.access.assert_awaited_once()
        self.session.add.assert_not_called()
        self.session.commit.assert_not_awaited()

    async def test_audit_failure_rolls_back_review_and_latest_projection(self):
        self.audit.side_effect = RuntimeError("synthetic audit failure")

        with self.assertRaisesRegex(RuntimeError, "synthetic audit failure"):
            await self.review()

        self.session.flush.assert_awaited_once()
        self.session.commit.assert_not_awaited()
        self.session.rollback.assert_awaited_once()
