"""ML-72 correction workflows using synthetic PostgreSQL data only."""

import os
from datetime import UTC, datetime
from unittest import IsolatedAsyncioTestCase, skipUnless
from unittest.mock import patch
from uuid import UUID

from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.database.session import get_session
from app.main import app
from app.modules.audit.models import ApiIdempotencyRecord, AuditEvent
from app.modules.clinical_records.models import ConditionsModel, RecordCorrectionsModel
from app.modules.consent.models import AccessGrant
from app.modules.identity.auth import get_current_user
from app.modules.identity.request_limits import require_authenticated_rate_limit
from tests import test_clinical_records_postgres as clinical_fixtures

TEST_DATABASE_URL = os.getenv("ML72_TEST_DATABASE_URL")


@skipUnless(TEST_DATABASE_URL, "Set ML72_TEST_DATABASE_URL to an isolated migrated test database")
class ClinicalCorrectionPostgresTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        engine = create_async_engine(TEST_DATABASE_URL)
        self.addAsyncCleanup(engine.dispose)
        connection = await engine.connect()
        self.addAsyncCleanup(connection.close)
        transaction = await connection.begin()
        self.addAsyncCleanup(transaction.rollback)
        self.db = AsyncSession(
            bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint"
        )
        self.addAsyncCleanup(self.db.close)
        self.patient = await clinical_fixtures.ClinicalPostgresTests.user(self, "patient")
        self.other_patient = await clinical_fixtures.ClinicalPostgresTests.user(self, "patient")
        self.doctor = await clinical_fixtures.ClinicalPostgresTests.user(self, "doctor")
        self.other_doctor = await clinical_fixtures.ClinicalPostgresTests.user(self, "doctor")
        await self.db.commit()
        self.actor = self.patient

        async def session():
            try:
                yield self.db
            finally:
                for row in list(self.db.identity_map.values()):
                    await self.db.refresh(row)

        async def actor():
            return self.actor

        overrides = patch.dict(
            app.dependency_overrides,
            {
                get_session: session,
                get_current_user: actor,
                require_authenticated_rate_limit: lambda: None,
            },
        )
        overrides.start()
        self.addCleanup(overrides.stop)
        self.client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
        self.addAsyncCleanup(self.client.aclose)
        self.path = f"/api/v1/patients/{self.patient.id}/clinical-records"
        self.body = {
            "type": "condition",
            "title": "Synthetic condition",
            "description": "Synthetic details",
            "clinical_code": "SYN-ML72",
            "recorded_at": "2026-11-23T10:00:00+05:30",
        }

    async def context(self, doctor=None, *, category="history_allergies"):
        return await clinical_fixtures.ClinicalPostgresTests.context(
            self, doctor=doctor or self.doctor, category=category
        )

    async def create_professional_record(self, doctor=None):
        doctor = doctor or self.doctor
        _, consultation = await self.context(doctor=doctor)
        self.actor = doctor
        response = await self.client.post(
            self.path, json=self.body | {"consultation_id": str(consultation.id)}
        )
        self.assertEqual(response.status_code, 201, response.text)
        return response.json(), consultation

    async def test_patient_version_workflow_history_audit_and_retry(self):
        created = await self.client.post(self.path, json=self.body)
        self.assertEqual(created.status_code, 201, created.text)
        original = created.json()
        path = f"/api/v1/clinical-records/{original['id']}"
        version_path = path + "/versions"
        history_path = path + "/history"
        version_body = self.body | {
            "title": "Corrected synthetic condition",
            "reason": "Corrected a synthetic test typo",
            "recorded_at": "2026-11-23T11:00:00+05:30",
        }
        headers = {"Idempotency-Key": "ml72-version-retry-01"}

        first = await self.client.post(version_path, json=version_body, headers=headers)
        replay = await self.client.post(version_path, json=version_body, headers=headers)
        self.assertEqual(first.status_code, 201, first.text)
        self.assertEqual(replay.status_code, 201, replay.text)
        self.assertEqual(replay.json(), first.json())
        self.assertEqual(first.json()["source"], "patient")
        self.assertEqual(first.json()["recorded_by"], str(self.patient.id))
        self.assertEqual(first.json()["supersedes_id"], original["id"])
        self.assertEqual(first.json()["correction_reason"], version_body["reason"])
        self.assertEqual(first.json()["title"], version_body["title"])

        original_row = await self.db.get(ConditionsModel, UUID(original["id"]))
        self.assertEqual(original_row.condition_name, original["title"])
        self.assertEqual(original_row.source, "patient")
        self.assertEqual(original_row.status, "superseded")
        history = await self.client.get(history_path + "?page_size=1")
        self.assertEqual(history.status_code, 200, history.text)
        self.assertEqual(history.json()["total"], 2)
        self.assertEqual(len(history.json()["items"]), 1)
        full = (await self.client.get(history_path + "?page=2&page_size=1")).json()
        self.assertEqual(
            {history.json()["items"][0]["id"], full["items"][0]["id"]},
            {original["id"], first.json()["id"]},
        )
        self.assertEqual(history.json()["items"][0]["id"], original["id"])
        self.assertEqual(full["items"][0]["id"], first.json()["id"])
        descendant_history = await self.client.get(
            f"/api/v1/clinical-records/{first.json()['id']}/history"
        )
        self.assertEqual(descendant_history.status_code, 200, descendant_history.text)
        self.assertEqual(descendant_history.json()["total"], 2)
        self.assertEqual(
            [item["id"] for item in descendant_history.json()["items"]],
            [original["id"], first.json()["id"]],
        )
        corrected_events = await self.db.scalar(
            select(func.count())
            .select_from(AuditEvent)
            .where(
                AuditEvent.action == "clinical_record.corrected",
                AuditEvent.target_id == UUID(first.json()["id"]),
            )
        )
        self.assertEqual(corrected_events, 1)
        idem_records = await self.db.scalar(
            select(func.count())
            .select_from(ApiIdempotencyRecord)
            .where(
                ApiIdempotencyRecord.operation_key == "createClinicalRecordVersion",
                ApiIdempotencyRecord.target_key == original["id"],
            )
        )
        self.assertEqual(idem_records, 1)

        mismatch = await self.client.post(
            version_path,
            json=version_body | {"title": "Different body"},
            headers=headers,
        )
        self.assertEqual(mismatch.status_code, 409, mismatch.text)
        self.assertEqual(mismatch.json()["code"], "IDEMPOTENCY_CONFLICT")

    async def test_patient_correction_request_and_verified_author_decision(self):
        original, consultation = await self.create_professional_record()
        self.actor = self.patient
        correction_path = f"/api/v1/clinical-records/{original['id']}/correction-requests"
        create_headers = {"Idempotency-Key": "ml72-correction-retry-01"}
        request_body = {"reason": "The synthetic diagnosis detail is incorrect."}
        first = await self.client.post(correction_path, json=request_body, headers=create_headers)
        replay = await self.client.post(correction_path, json=request_body, headers=create_headers)
        self.assertEqual(first.status_code, 201, first.text)
        self.assertEqual(replay.json(), first.json())
        correction_id = first.json()["id"]
        self.assertEqual(first.json()["request_status"], "open")
        self.assertEqual(first.json()["condition_id"], original["id"])
        self.assertEqual(first.json()["requested_by"], str(self.patient.id))
        mismatched_retry = await self.client.post(
            correction_path,
            json={"reason": "Different synthetic request reason"},
            headers=create_headers,
        )
        self.assertEqual(mismatched_retry.status_code, 409, mismatched_retry.text)
        self.assertEqual(mismatched_retry.json()["code"], "IDEMPOTENCY_CONFLICT")

        duplicate = await self.client.post(
            correction_path,
            json={"reason": "A second open request"},
            headers={"Idempotency-Key": "ml72-correction-duplicate"},
        )
        self.assertEqual(duplicate.status_code, 409, duplicate.text)

        patient_list = await self.client.get(correction_path)
        self.assertEqual(patient_list.status_code, 200, patient_list.text)
        self.assertEqual(patient_list.json()["total"], 1)

        self.actor = self.doctor
        decision_path = f"/api/v1/correction-requests/{correction_id}/decision"
        rejected_body = {"request_status": "rejected", "reason": "Reviewed synthetic request."}
        rejected = await self.client.post(
            decision_path,
            json=rejected_body,
            headers={"Idempotency-Key": "ml72-decision-reject-first"},
        )
        self.assertEqual(rejected.status_code, 201, rejected.text)
        self.assertEqual(rejected.json()["request_status"], "rejected")
        rejected_replay = await self.client.post(
            decision_path,
            json=rejected_body,
            headers={"Idempotency-Key": "ml72-decision-reject-first"},
        )
        self.assertEqual(rejected_replay.json(), rejected.json())

        self.actor = self.patient
        second_request = await self.client.post(
            correction_path,
            json={"reason": "A later synthetic correction request"},
            headers={"Idempotency-Key": "ml72-correction-second"},
        )
        self.assertEqual(second_request.status_code, 201, second_request.text)
        accepted_correction_id = second_request.json()["id"]
        first_page = await self.client.get(correction_path + "?page_size=1")
        second_page = await self.client.get(correction_path + "?page=2&page_size=1")
        self.assertEqual(first_page.status_code, 200, first_page.text)
        self.assertEqual(second_page.status_code, 200, second_page.text)
        self.assertEqual(first_page.json()["total"], 2)
        self.assertEqual(
            {first_page.json()["items"][0]["id"], second_page.json()["items"][0]["id"]},
            {correction_id, accepted_correction_id},
        )
        self.assertEqual((await self.client.get(correction_path + "?page=0")).status_code, 422)
        self.assertEqual(
            (await self.client.get(correction_path + "?page_size=101")).status_code,
            422,
        )

        self.actor = self.doctor
        version_body = self.body | {
            "consultation_id": str(consultation.id),
            "title": "Corrected synthetic professional entry",
            "reason": "Corrected per patient request",
        }
        replacement = await self.client.post(
            f"/api/v1/clinical-records/{original['id']}/versions",
            json=version_body,
            headers={"Idempotency-Key": "ml72-doctor-version-01"},
        )
        self.assertEqual(replacement.status_code, 201, replacement.text)
        self.assertEqual(replacement.json()["source"], "doctor")
        self.assertEqual(replacement.json()["recorded_by"], str(self.doctor.id))
        decision_path = f"/api/v1/correction-requests/{accepted_correction_id}/decision"
        decision_body = {
            "request_status": "accepted",
            "reason": "Accepted and linked the appended replacement version.",
            "replacement_record_id": replacement.json()["id"],
        }
        wrong_link = await self.client.post(
            decision_path,
            json=decision_body | {"replacement_record_id": original["id"]},
            headers={"Idempotency-Key": "ml72-decision-wrong-link"},
        )
        self.assertEqual(wrong_link.status_code, 422, wrong_link.text)
        decided = await self.client.post(
            decision_path,
            json=decision_body,
            headers={"Idempotency-Key": "ml72-decision-retry-01"},
        )
        self.assertEqual(decided.status_code, 201, decided.text)
        self.assertEqual(decided.json()["request_status"], "accepted")
        self.assertEqual(decided.json()["reviewed_by"], str(self.doctor.id))
        self.assertEqual(decided.json()["replacement_record_id"], replacement.json()["id"])
        self.assertTrue(decided.json()["reviewed_at"])

        same_decision = await self.client.post(
            decision_path,
            json=decision_body,
            headers={"Idempotency-Key": "ml72-decision-retry-01"},
        )
        self.assertEqual(same_decision.json(), decided.json())
        mismatch_decision = await self.client.post(
            decision_path,
            json=decision_body | {"reason": "Different synthetic decision"},
            headers={"Idempotency-Key": "ml72-decision-retry-01"},
        )
        self.assertEqual(mismatch_decision.status_code, 409, mismatch_decision.text)
        self.assertEqual(mismatch_decision.json()["code"], "IDEMPOTENCY_CONFLICT")
        doctor_list = await self.client.get(correction_path)
        self.assertEqual(doctor_list.status_code, 200, doctor_list.text)
        self.assertEqual(
            {item["id"] for item in doctor_list.json()["items"]},
            {correction_id, accepted_correction_id},
        )

        closed_request = await self.client.post(
            decision_path,
            json=decision_body,
            headers={"Idempotency-Key": "ml72-decision-new-key"},
        )
        self.assertEqual(closed_request.status_code, 409, closed_request.text)
        self.assertEqual(closed_request.json()["code"], "INVALID_STATE")

        original_row = await self.db.get(ConditionsModel, UUID(original["id"]))
        self.assertEqual(original_row.condition_name, original["title"])
        self.assertEqual(original_row.recorded_by, self.doctor.id)
        self.assertEqual(original_row.source, "doctor")
        correction_row = await self.db.get(RecordCorrectionsModel, UUID(accepted_correction_id))
        self.assertEqual(correction_row.request_status, "accepted")
        self.assertEqual(correction_row.resolution_reason, decision_body["reason"])
        audit_count = await self.db.scalar(
            select(func.count())
            .select_from(AuditEvent)
            .where(
                AuditEvent.action == "clinical_record.correction_decided",
                AuditEvent.target_id == UUID(accepted_correction_id),
            )
        )
        self.assertEqual(audit_count, 1)
        request_audit_count = await self.db.scalar(
            select(func.count())
            .select_from(AuditEvent)
            .where(
                AuditEvent.action == "clinical_record.correction_requested",
                AuditEvent.target_id == UUID(correction_id),
            )
        )
        self.assertEqual(request_audit_count, 1)

    async def test_ownership_author_and_state_are_enforced(self):
        original, consultation = await self.create_professional_record()
        path = f"/api/v1/clinical-records/{original['id']}/versions"
        version_body = self.body | {
            "consultation_id": str(consultation.id),
            "reason": "Synthetic correction",
        }
        self.actor = self.other_doctor
        await self.context(doctor=self.other_doctor)
        unauthorized = await self.client.post(
            path, json=version_body, headers={"Idempotency-Key": "ml72-other-doctor"}
        )
        self.assertIn(unauthorized.status_code, (403, 404))

        self.actor = self.patient
        request_path = f"/api/v1/clinical-records/{original['id']}/correction-requests"
        patient_request = await self.client.post(
            request_path,
            json={"reason": "Synthetic error"},
            headers={"Idempotency-Key": "ml72-auth-request-01"},
        )
        self.assertEqual(patient_request.status_code, 201, patient_request.text)
        decision_path = f"/api/v1/correction-requests/{patient_request.json()['id']}/decision"
        not_author = await self.client.post(
            decision_path,
            json={"request_status": "rejected", "reason": "Not the author"},
            headers={"Idempotency-Key": "ml72-not-author-01"},
        )
        self.assertIn(not_author.status_code, (403, 404))

        grant = await self.db.get(AccessGrant, consultation.grant_id)
        grant.status = "revoked"
        grant.revoked_at = datetime.now(UTC)
        await self.db.commit()
        self.actor = self.doctor
        revoked_access = await self.client.get(request_path)
        self.assertEqual(revoked_access.status_code, 404, revoked_access.text)

        self.actor = self.other_patient
        concealed = await self.client.get(f"/api/v1/clinical-records/{original['id']}/history")
        self.assertEqual(concealed.status_code, 404, concealed.text)

    async def test_failed_audit_rolls_back_version_and_idempotency(self):
        created = await self.client.post(self.path, json=self.body)
        original = created.json()
        with patch("app.modules.clinical_records.service.append_event", side_effect=RuntimeError()):
            response = await self.client.post(
                f"/api/v1/clinical-records/{original['id']}/versions",
                json=self.body | {"reason": "Synthetic rollback"},
                headers={"Idempotency-Key": "ml72-audit-rollback"},
            )
        self.assertEqual(response.status_code, 500)
        row = await self.db.get(ConditionsModel, UUID(original["id"]))
        self.assertEqual(row.status, "active")
        count = await self.db.scalar(
            select(func.count())
            .select_from(ConditionsModel)
            .where(ConditionsModel.supersedes_id == UUID(original["id"]))
        )
        self.assertEqual(count, 0)
        idem = await self.db.scalar(
            select(func.count())
            .select_from(ApiIdempotencyRecord)
            .where(ApiIdempotencyRecord.idempotency_key == "ml72-audit-rollback")
        )
        self.assertEqual(idem, 0)
