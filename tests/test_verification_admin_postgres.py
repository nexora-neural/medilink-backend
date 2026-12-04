"""ML-48 integration checks against a separately provisioned PostgreSQL database."""

import hashlib
import os
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, skipUnless
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.database.session import get_session
from app.main import app
from app.modules.audit.models import AuditEvent
from app.modules.documents.enum import RecordSource
from app.modules.documents.models import Document
from app.modules.identity.auth import get_current_user
from app.modules.identity.models import Role, User, UserRole
from app.modules.identity.request_limits import require_authenticated_rate_limit
from app.modules.organizations.models import Organization
from app.modules.profiles.models import ProfessionalProfile
from app.modules.verification import service
from app.modules.verification.models import (
    VerificationApplication,
    VerificationApplicationDocument,
    VerificationDecision,
)

TEST_DATABASE_URL = os.getenv("ML48_TEST_DATABASE_URL")
BASE_PATH = "/api/v1/admin/verification-applications"


@skipUnless(TEST_DATABASE_URL, "Set ML48_TEST_DATABASE_URL to a dedicated migrated test database")
class VerificationAdminPostgreSQLTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine(TEST_DATABASE_URL)
        self.connection = await self.engine.connect()
        self.transaction = await self.connection.begin()
        self.session = AsyncSession(
            bind=self.connection, expire_on_commit=False, join_transaction_mode="create_savepoint"
        )
        self.roles = {}
        for code in ("admin", "patient", "doctor", "pharmacist", "lab_staff", "super_admin"):
            role = await self.session.scalar(select(Role).where(Role.code == code))
            if role is None:
                role = Role(code=code, label=code)
                self.session.add(role)
                await self.session.flush()
            self.roles[code] = role.id

        self.reviewer = await self._create_user("ML48 reviewer", "admin")
        self.applicant = await self._create_user("ML48 applicant")
        self.applicant_id = self.applicant.id
        self.profile = ProfessionalProfile(
            user_id=self.applicant.id,
            role="doctor",
            doctor_reference=uuid4().hex,
            registration_number="SLMC-ML48-TEST",
            verification_status="pending",
        )
        self.session.add(self.profile)
        self.application = VerificationApplication(
            user_id=self.applicant.id,
            role="doctor",
            registration_number="SLMC-ML48-TEST",
            status="pending",
        )
        self.session.add(self.application)
        await self.session.flush()
        self.application_id = self.application.id
        await self.session.commit()
        self.actor = self.reviewer

        async def session_override():
            yield self.session

        async def current_user_override():
            return self.actor

        async def rate_limit_override():
            return None

        self.overrides = patch.dict(
            app.dependency_overrides,
            {
                get_session: session_override,
                get_current_user: current_user_override,
                require_authenticated_rate_limit: rate_limit_override,
            },
        )
        self.overrides.start()
        self.client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")

    async def asyncTearDown(self):
        await self.client.aclose()
        self.overrides.stop()
        await self.session.close()
        await self.transaction.rollback()
        await self.connection.close()
        await self.engine.dispose()

    async def _create_user(self, name, role=None):
        user = User(firebase_uid=str(uuid4()), display_name=name, status="active")
        self.session.add(user)
        await self.session.flush()
        if role is not None:
            self.session.add(UserRole(user_id=user.id, role_id=self.roles[role]))
            await self.session.flush()
        return user

    async def _create_verification_evidence(self, filename, content, *, include_sha256=True):
        document = Document(
            owner_user_id=self.applicant.id,
            uploaded_by=self.applicant.id,
            patient_user_id=None,
            source=RecordSource.DOCTOR,
            document_type="verification_evidence",
            original_filename=filename,
            storage_key=f"test/{uuid4()}",
            media_type="application/pdf",
            byte_size=len(content),
            sha256=hashlib.sha256(content).hexdigest() if include_sha256 else None,
        )
        self.session.add(document)
        await self.session.flush()
        return document

    async def test_verification_pdf_owner_and_cross_user_download(self):
        other = await self._create_user("PV07 synthetic other applicant")
        other_application = VerificationApplication(
            user_id=other.id, role="doctor", registration_number="PV07-SYNTHETIC", status="pending"
        )
        self.session.add(other_application)
        await self.session.flush()
        docs = []
        owners_and_applications = (
            (self.applicant, self.application, "applicant-one"),
            (other, other_application, "applicant-two"),
        )
        pdf_by_storage_key = {}
        for owner, application, label in owners_and_applications:
            pdf = f"%PDF-1.4\nPV07 synthetic evidence for {label}\n%%EOF\n".encode()
            doc = Document(
                owner_user_id=owner.id,
                uploaded_by=owner.id,
                patient_user_id=None,
                source=RecordSource.DOCTOR,
                document_type="verification_evidence",
                original_filename=f"{label}.pdf",
                storage_key=f"test/{uuid4()}",
                media_type="application/pdf",
                byte_size=len(pdf),
            )
            self.session.add(doc)
            await self.session.flush()
            self.session.add(
                VerificationApplicationDocument(
                    application_id=application.id, document_id=doc.id, attached_by=owner.id
                )
            )
            docs.append(doc)
            pdf_by_storage_key[doc.storage_key] = pdf
        await self.session.flush()
        with TemporaryDirectory(prefix="pv07_") as directory:
            path_by_storage_key = {}
            for index, (storage_key, pdf) in enumerate(pdf_by_storage_key.items()):
                path = Path(directory) / f"synthetic-{index}.pdf"
                path.write_bytes(pdf)
                path_by_storage_key[storage_key] = path
            with patch(
                "app.modules.documents.router.storage.get_download_path",
                side_effect=path_by_storage_key.__getitem__,
            ) as storage:
                for owner, outsider, doc in (
                    (self.applicant, other, docs[0]),
                    (other, self.applicant, docs[1]),
                ):
                    self.actor = owner
                    calls = storage.call_count
                    response = await self.client.get(f"/api/v1/documents/{doc.id}/content")
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertEqual(response.content, pdf_by_storage_key[doc.storage_key])
                    other_storage_key = next(
                        key for key in pdf_by_storage_key if key != doc.storage_key
                    )
                    self.assertNotEqual(
                        response.content,
                        pdf_by_storage_key[other_storage_key],
                    )
                    self.assertEqual(storage.call_count, calls + 1)
                    self.assertEqual(storage.call_args.args, (doc.storage_key,))
                    calls = storage.call_count
                    self.actor = outsider
                    response = await self.client.get(f"/api/v1/documents/{doc.id}/content")
                    self.assertEqual(response.status_code, 404, response.text)
                    self.assertEqual(storage.call_count, calls)
                self.actor = self.reviewer
                calls = storage.call_count
                response = await self.client.get(f"/api/v1/documents/{docs[0].id}/content")
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.content, pdf_by_storage_key[docs[0].storage_key])
                self.assertEqual(storage.call_count, calls + 1)
                self.assertEqual(storage.call_args.args, (docs[0].storage_key,))

    async def test_approve_persists_application_role_history_and_audit(self):
        response = await self.client.get(
            BASE_PATH,
            params={"status": "pending", "role": "doctor", "page": 1, "page_size": 10},
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertGreaterEqual(response.json()["total"], 1)
        self.assertIn(
            str(self.application_id),
            {item["id"] for item in response.json()["items"]},
        )
        application = next(
            item for item in response.json()["items"] if item["id"] == str(self.application_id)
        )
        self.assertEqual(application["applicant_display_name"], self.applicant.display_name)

        response = await self.client.get(f"{BASE_PATH}/{self.application_id}")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["evidence_document_ids"], [])
        self.assertEqual(response.json()["applicant_display_name"], self.applicant.display_name)

        response = await self.client.post(
            f"{BASE_PATH}/{self.application_id}/decision",
            json={"status": "approved", "reason": "SLMC details manually checked"},
        )
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.json()["status"], "approved")
        self.assertEqual(response.json()["reviewed_by"], str(self.reviewer.id))
        self.assertEqual(response.json()["review_reason"], "SLMC details manually checked")

        persisted_application = await self.session.get(VerificationApplication, self.application_id)
        persisted_profile = await self.session.get(ProfessionalProfile, self.applicant.id)
        decision = await self.session.scalar(
            select(VerificationDecision).where(
                VerificationDecision.application_id == self.application_id
            )
        )
        role_assignment = await self.session.get(
            UserRole, (self.applicant.id, self.roles["doctor"])
        )
        audit_event = await self.session.scalar(
            select(AuditEvent).where(
                AuditEvent.target_id == self.application_id,
                AuditEvent.action == "verification_application.decided",
            )
        )
        self.assertEqual(persisted_application.status, "approved")
        self.assertEqual(persisted_profile.verification_status, "approved")
        self.assertEqual(decision.reviewer_user_id, self.reviewer.id)
        self.assertEqual(decision.reason, "SLMC details manually checked")
        self.assertEqual(decision.decided_at, persisted_application.reviewed_at)
        self.assertEqual(role_assignment.assigned_by, self.reviewer.id)
        self.assertIsNone(role_assignment.revoked_at)
        self.assertEqual(audit_event.actor_user_id, self.reviewer.id)
        self.assertNotIn("SLMC details manually checked", str(audit_event.metadata_))

        response = await self.client.get(f"{BASE_PATH}/{self.application_id}/decisions")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["total"], 1)
        self.assertEqual(response.json()["items"][0]["reviewer_user_id"], str(self.reviewer.id))
        self.assertEqual(
            response.json()["items"][0]["reviewer_display_name"], self.reviewer.display_name
        )

    async def test_pending_applicant_submits_and_reads_own_evidence_without_role(self):
        await self.session.delete(self.application)
        await self.session.flush()
        evidence = Document(
            owner_user_id=self.applicant.id,
            uploaded_by=self.applicant.id,
            patient_user_id=None,
            source=RecordSource.DOCTOR,
            document_type="verification_evidence",
            original_filename="registration.pdf",
            storage_key=f"test/{uuid4()}",
            media_type="application/pdf",
            byte_size=1,
        )
        self.session.add(evidence)
        await self.session.flush()
        self.actor = self.applicant

        response = await self.client.post(
            "/api/v1/verification-applications",
            json={
                "role": "doctor",
                "registration_number": "SLMC-ML48-PENDING",
                "evidence_document_ids": [str(evidence.id)],
            },
        )
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.json()["status"], "pending")
        self.assertEqual(response.json()["evidence_document_ids"], [str(evidence.id)])
        self.assertIsNone(
            await self.session.scalar(
                select(UserRole).where(
                    UserRole.user_id == self.applicant.id,
                    UserRole.role_id == self.roles["doctor"],
                    UserRole.revoked_at.is_(None),
                )
            )
        )

        listed = await self.client.get("/api/v1/me/verification-applications")
        self.assertEqual(listed.status_code, 200, listed.text)
        self.assertEqual(listed.json()["items"][0]["evidence_document_ids"], [str(evidence.id)])

        metadata = await self.client.get(f"/api/v1/documents/{evidence.id}")
        self.assertEqual(metadata.status_code, 200, metadata.text)
        self.assertEqual(metadata.json()["original_filename"], "registration.pdf")

        organization = Organization(
            name=f"ML-50 pending applicant lab {uuid4()}",
            type="laboratory",
            status="active",
        )
        self.session.add(organization)
        await self.session.flush()
        membership = await self.client.post(
            "/api/v1/me/memberships",
            json={"organization_id": str(organization.id), "role": "doctor"},
        )
        self.assertEqual(membership.status_code, 201, membership.text)
        self.assertEqual(membership.json()["status"], "pending")
        self.assertIsNone(
            await self.session.scalar(
                select(UserRole).where(
                    UserRole.user_id == self.applicant.id,
                    UserRole.role_id == self.roles["doctor"],
                    UserRole.revoked_at.is_(None),
                )
            )
        )

        # The applicant has no patient or professional role, so a protected
        # clinical workflow must remain unavailable while verification is pending.
        denied_clinical_access = await self.client.post(
            "/api/v1/lab-upload-requests",
            json={"laboratory_id": str(organization.id)},
        )
        self.assertEqual(denied_clinical_access.status_code, 403, denied_clinical_access.text)
        self.assertEqual(denied_clinical_access.json()["code"], "FORBIDDEN")

        other_user = await self._create_user("ML48 unrelated applicant")
        self.actor = other_user
        denied = await self.client.get(f"/api/v1/documents/{evidence.id}")
        self.assertEqual(denied.status_code, 404, denied.text)

    async def test_pv09_second_applicant_profile_edit_and_resubmission_preserve_owner_state(self):
        """An applicant's profile edits and resubmission stay scoped to that applicant."""
        self.profile.registration_number = "SLMC-PV09-OWNER"
        self.profile.workplace = "Owner Synthetic Clinic"
        self.profile.qualifications = "Owner Synthetic Qualification"
        self.profile.specialty = "Owner Synthetic Specialty"
        self.profile.verification_status = "rejected"
        self.application.registration_number = "SLMC-PV09-OWNER"
        self.application.workplace = "Owner Synthetic Clinic"
        self.application.status = "rejected"

        other = await self._create_user("PV09 synthetic second applicant")
        other_profile = ProfessionalProfile(
            user_id=other.id,
            role="doctor",
            doctor_reference=uuid4().hex,
            registration_number="SLMC-PV09-SECOND-OLD",
            workplace="Second Applicant Old Clinic",
            qualifications="Second Applicant Old Qualification",
            specialty="Second Applicant Old Specialty",
            verification_status="rejected",
        )
        other_previous_application = VerificationApplication(
            user_id=other.id,
            role="doctor",
            registration_number="SLMC-PV09-SECOND-OLD",
            workplace="Second Applicant Old Clinic",
            status="rejected",
        )
        evidence = Document(
            owner_user_id=other.id,
            uploaded_by=other.id,
            patient_user_id=None,
            source=RecordSource.DOCTOR,
            document_type="verification_evidence",
            original_filename="pv09-second-applicant.pdf",
            storage_key=f"test/{uuid4()}",
            media_type="application/pdf",
            byte_size=1,
        )
        self.session.add_all([other_profile, other_previous_application, evidence])
        await self.session.flush()
        await self.session.commit()
        await self.session.refresh(self.profile)
        await self.session.refresh(self.application)

        owner_profile_before = {
            "user_id": self.profile.user_id,
            "doctor_reference": self.profile.doctor_reference,
            "role": self.profile.role,
            "registration_number": self.profile.registration_number,
            "workplace": self.profile.workplace,
            "qualifications": self.profile.qualifications,
            "specialty": self.profile.specialty,
            "verification_status": self.profile.verification_status,
        }
        owner_application_before = {
            "id": self.application.id,
            "user_id": self.application.user_id,
            "role": self.application.role,
            "registration_number": self.application.registration_number,
            "workplace": self.application.workplace,
            "status": self.application.status,
        }

        self.actor = other
        updated_profile = await self.client.put(
            "/api/v1/me/professional-profile",
            json={
                "role": "doctor",
                "registration_number": "SLMC-PV09-SECOND-UPDATED",
                "workplace": "Second Applicant Updated Clinic",
                "qualifications": "Second Applicant Updated Qualification",
                "specialty": "Second Applicant Updated Specialty",
            },
        )
        self.assertEqual(updated_profile.status_code, 200, updated_profile.text)
        self.assertEqual(
            updated_profile.json()["registration_number"], "SLMC-PV09-SECOND-UPDATED"
        )
        self.assertEqual(updated_profile.json()["workplace"], "Second Applicant Updated Clinic")

        resubmission = await self.client.post(
            "/api/v1/verification-applications",
            json={
                "role": "doctor",
                "registration_number": "SLMC-PV09-SECOND-UPDATED",
                "workplace": "Second Applicant Updated Clinic",
                "evidence_document_ids": [str(evidence.id)],
            },
        )
        self.assertEqual(resubmission.status_code, 201, resubmission.text)
        submitted_application = resubmission.json()
        self.assertEqual(submitted_application["user_id"], str(other.id))
        self.assertEqual(submitted_application["status"], "pending")
        self.assertEqual(submitted_application["registration_number"], "SLMC-PV09-SECOND-UPDATED")
        self.assertEqual(submitted_application["evidence_document_ids"], [str(evidence.id)])
        self.assertNotEqual(submitted_application["id"], str(other_previous_application.id))

        own_applications = await self.client.get("/api/v1/me/verification-applications")
        self.assertEqual(own_applications.status_code, 200, own_applications.text)
        own_application_ids = {item["id"] for item in own_applications.json()["items"]}
        self.assertIn(submitted_application["id"], own_application_ids)
        self.assertIn(str(other_previous_application.id), own_application_ids)
        self.assertNotIn(str(self.application_id), own_application_ids)

        persisted_owner_profile = await self.session.scalar(
            select(ProfessionalProfile)
            .where(ProfessionalProfile.user_id == self.applicant_id)
            .execution_options(populate_existing=True)
        )
        persisted_owner_application = await self.session.scalar(
            select(VerificationApplication)
            .where(VerificationApplication.id == self.application_id)
            .execution_options(populate_existing=True)
        )
        persisted_second_profile = await self.session.scalar(
            select(ProfessionalProfile)
            .where(ProfessionalProfile.user_id == other.id)
            .execution_options(populate_existing=True)
        )
        persisted_second_application = await self.session.scalar(
            select(VerificationApplication)
            .where(VerificationApplication.id == UUID(submitted_application["id"]))
            .execution_options(populate_existing=True)
        )

        self.assertEqual(
            {
                "user_id": persisted_owner_profile.user_id,
                "doctor_reference": persisted_owner_profile.doctor_reference,
                "role": persisted_owner_profile.role,
                "registration_number": persisted_owner_profile.registration_number,
                "workplace": persisted_owner_profile.workplace,
                "qualifications": persisted_owner_profile.qualifications,
                "specialty": persisted_owner_profile.specialty,
                "verification_status": persisted_owner_profile.verification_status,
            },
            owner_profile_before,
        )
        self.assertEqual(
            {
                "id": persisted_owner_application.id,
                "user_id": persisted_owner_application.user_id,
                "role": persisted_owner_application.role,
                "registration_number": persisted_owner_application.registration_number,
                "workplace": persisted_owner_application.workplace,
                "status": persisted_owner_application.status,
            },
            owner_application_before,
        )
        self.assertEqual(persisted_second_profile.registration_number, "SLMC-PV09-SECOND-UPDATED")
        self.assertEqual(persisted_second_profile.workplace, "Second Applicant Updated Clinic")
        self.assertEqual(persisted_second_profile.verification_status, "pending")
        self.assertEqual(persisted_second_application.user_id, other.id)
        self.assertEqual(persisted_second_application.status, "pending")
    async def test_foreign_evidence_submission_is_concealed_and_audited_denied(self):
        await self.session.delete(self.application)
        self.profile.verification_status = "not_submitted"
        other = await self._create_user("ML48 synthetic evidence owner")
        evidence = Document(
            owner_user_id=other.id,
            uploaded_by=other.id,
            patient_user_id=None,
            source=RecordSource.DOCTOR,
            document_type="verification_evidence",
            original_filename="synthetic-foreign-evidence.pdf",
            storage_key=f"test/{uuid4()}",
            media_type="application/pdf",
            byte_size=1,
        )
        self.session.add(evidence)
        await self.session.commit()
        self.actor = self.applicant

        previous_factory = getattr(app.state, "audit_session_factory", None)

        @asynccontextmanager
        async def audit_session():
            yield self.session

        app.state.audit_session_factory = audit_session
        try:
            response = await self.client.post(
                "/api/v1/verification-applications",
                json={
                    "role": "doctor",
                    "registration_number": "SLMC-ML48-FOREIGN",
                    "evidence_document_ids": [str(evidence.id)],
                },
            )
            self.assertEqual(response.status_code, 404, response.text)
            event = await self.session.scalar(
                select(AuditEvent).where(
                    AuditEvent.request_id == response.headers["x-request-id"],
                    AuditEvent.action == "api.request",
                )
            )
            self.assertIsNotNone(event)
            self.assertEqual(event.outcome, "denied")
        finally:
            if previous_factory is None:
                del app.state.audit_session_factory
            else:
                app.state.audit_session_factory = previous_factory

    async def test_more_info_resubmission_requires_new_evidence_and_preserves_history(self):
        original_content = b"%PDF-1.4\nML-269 original synthetic evidence\n%%EOF\n"
        additional_content = b"%PDF-1.4\nML-269 requested synthetic evidence\n%%EOF\n"
        original = await self._create_verification_evidence(
            "ML51-QA-Original-Evidence.pdf", original_content
        )
        self.session.add(
            VerificationApplicationDocument(
                application_id=self.application.id,
                document_id=original.id,
                attached_by=self.applicant.id,
            )
        )
        await self.session.flush()

        decision = await self.client.post(
            f"{BASE_PATH}/{self.application_id}/decision",
            json={
                "status": "more_info_requested",
                "reason": "Please upload ML51-QA-Additional-Evidence.pdf.",
            },
        )
        self.assertEqual(decision.status_code, 201, decision.text)
        self.assertEqual(decision.json()["status"], "more_info_requested")

        # Re-uploading the original PDF creates a new document ID, but the digest
        # proves that it is still the same evidence and must not satisfy the request.
        duplicate_original = await self._create_verification_evidence(
            "ML51-QA-Original-Evidence.pdf", original_content
        )
        duplicate_original_id = duplicate_original.id
        await self.session.commit()
        self.actor = self.applicant
        rejected = await self.client.post(
            "/api/v1/verification-applications",
            json={
                "role": "doctor",
                "registration_number": "SLMC-ML48-TEST",
                "evidence_document_ids": [str(duplicate_original_id)],
            },
        )
        self.assertEqual(rejected.status_code, 409, rejected.text)
        self.assertEqual(rejected.json()["code"], "INVALID_STATE")
        self.assertIn("additional evidence", rejected.json()["message"].lower())

        await self.session.refresh(self.application)
        await self.session.refresh(self.profile)
        await self.session.refresh(self.applicant)
        self.assertEqual(self.application.status, "more_info_requested")
        self.assertEqual(self.profile.verification_status, "more_info_requested")
        own_after_rejection = await self.client.get("/api/v1/me/verification-applications")
        self.assertEqual(own_after_rejection.status_code, 200, own_after_rejection.text)
        self.assertEqual(own_after_rejection.json()["total"], 1)
        self.assertEqual(own_after_rejection.json()["items"][0]["status"], "more_info_requested")
        self.assertEqual(
            await self.session.scalar(
                select(AuditEvent.id).where(
                    AuditEvent.action == "verification_application.submitted",
                    AuditEvent.target_id == self.application_id,
                )
            ),
            None,
        )

        # Model a separate committed upload request after the rejection.
        additional = await self._create_verification_evidence(
            "ML51-QA-Additional-Evidence.pdf", additional_content
        )
        accepted = await self.client.post(
            "/api/v1/verification-applications",
            json={
                "role": "doctor",
                "registration_number": "SLMC-ML48-TEST",
                "evidence_document_ids": [str(duplicate_original_id), str(additional.id)],
            },
        )
        self.assertEqual(accepted.status_code, 201, accepted.text)
        self.assertEqual(accepted.json()["status"], "pending")
        self.assertEqual(
            accepted.json()["evidence_document_ids"],
            [str(duplicate_original_id), str(additional.id)],
        )

        await self.session.refresh(self.application)
        await self.session.refresh(self.profile)
        self.assertEqual(self.application.status, "more_info_requested")
        self.assertEqual(self.profile.verification_status, "pending")
        decisions = await self.session.scalars(
            select(VerificationDecision).where(
                VerificationDecision.application_id == self.application_id
            )
        )
        self.assertEqual(len(decisions.all()), 1)
        own_after_resubmission = await self.client.get("/api/v1/me/verification-applications")
        self.assertEqual(own_after_resubmission.status_code, 200, own_after_resubmission.text)
        self.assertEqual(own_after_resubmission.json()["total"], 2)
        listed_by_id = {item["id"]: item for item in own_after_resubmission.json()["items"]}
        self.assertEqual(listed_by_id[accepted.json()["id"]]["status"], "pending")
        self.assertEqual(listed_by_id[str(self.application_id)]["status"], "more_info_requested")
        self.assertEqual(
            await self.session.scalar(
                select(AuditEvent.id).where(
                    AuditEvent.action == "verification_application.submitted",
                    AuditEvent.target_id == accepted.json()["id"],
                )
            ) is not None,
            True,
        )

    async def test_hashless_previous_evidence_rejects_identical_content_with_renamed_file(self):
        original_content = b"%PDF-1.4\nlegacy evidence with missing digest\n%%EOF\n"
        original = await self._create_verification_evidence(
            "original-evidence.pdf", original_content, include_sha256=False
        )
        self.session.add(
            VerificationApplicationDocument(
                application_id=self.application_id,
                document_id=original.id,
                attached_by=self.applicant.id,
            )
        )
        await self.session.flush()
        decision = await self.client.post(
            f"{BASE_PATH}/{self.application_id}/decision",
            json={"status": "more_info_requested", "reason": "Upload another document."},
        )
        self.assertEqual(decision.status_code, 201, decision.text)

        renamed_duplicate = await self._create_verification_evidence(
            "renamed-evidence.pdf", original_content
        )
        renamed_duplicate_id = renamed_duplicate.id
        await self.session.commit()
        self.actor = self.applicant

        with TemporaryDirectory(prefix="ml269_hashless_duplicate_") as directory:
            stored_file = Path(directory) / "legacy-evidence.pdf"
            stored_file.write_bytes(original_content)
            with patch(
                "app.modules.verification.service.storage.get_download_path",
                return_value=stored_file,
            ):
                response = await self.client.post(
                    "/api/v1/verification-applications",
                    json={
                        "role": "doctor",
                        "registration_number": "SLMC-ML48-TEST",
                        "evidence_document_ids": [str(renamed_duplicate_id)],
                    },
                )

        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()["code"], "INVALID_STATE")
        await self.session.refresh(self.application)
        await self.session.refresh(self.profile)
        self.assertEqual(self.application.status, "more_info_requested")
        self.assertEqual(self.profile.verification_status, "more_info_requested")

    async def test_hashless_previous_evidence_allows_different_content_with_same_metadata(
        self,
    ):
        original_content = b"%PDF-1.4\nolder evidence bytes here\n%%EOF\n"
        additional_content = b"%PDF-1.4\nnewer evidence bytes here\n%%EOF\n"
        self.assertEqual(len(original_content), len(additional_content))
        original = await self._create_verification_evidence(
            "evidence.pdf", original_content, include_sha256=False
        )
        self.session.add(
            VerificationApplicationDocument(
                application_id=self.application_id,
                document_id=original.id,
                attached_by=self.applicant.id,
            )
        )
        await self.session.flush()
        decision = await self.client.post(
            f"{BASE_PATH}/{self.application_id}/decision",
            json={"status": "more_info_requested", "reason": "Upload an updated document."},
        )
        self.assertEqual(decision.status_code, 201, decision.text)

        different_content_same_metadata = await self._create_verification_evidence(
            "evidence.pdf", additional_content
        )
        document_id = different_content_same_metadata.id
        await self.session.commit()
        self.actor = self.applicant

        with TemporaryDirectory(prefix="ml269_hashless_distinct_") as directory:
            stored_file = Path(directory) / "legacy-evidence.pdf"
            stored_file.write_bytes(original_content)
            with patch(
                "app.modules.verification.service.storage.get_download_path",
                return_value=stored_file,
            ):
                response = await self.client.post(
                    "/api/v1/verification-applications",
                    json={
                        "role": "doctor",
                        "registration_number": "SLMC-ML48-TEST",
                        "evidence_document_ids": [str(document_id)],
                    },
                )

        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.json()["status"], "pending")

    async def test_rejected_applicant_remains_without_role_and_cannot_use_clinical_flow(self):
        response = await self.client.post(
            f"{BASE_PATH}/{self.application_id}/decision",
            json={"status": "rejected", "reason": "Synthetic evidence mismatch"},
        )
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.json()["status"], "rejected")

        await self.session.refresh(self.profile)
        self.assertEqual(self.profile.verification_status, "rejected")
        self.assertIsNone(
            await self.session.scalar(
                select(UserRole).where(
                    UserRole.user_id == self.applicant_id,
                    UserRole.role_id == self.roles["doctor"],
                    UserRole.revoked_at.is_(None),
                )
            )
        )

        organization = Organization(
            name=f"ML-50 rejected applicant lab {uuid4()}",
            type="laboratory",
            status="active",
        )
        self.session.add(organization)
        await self.session.flush()
        self.actor = self.applicant
        denied = await self.client.post(
            "/api/v1/lab-upload-requests",
            json={"laboratory_id": str(organization.id)},
        )
        self.assertEqual(denied.status_code, 403, denied.text)
        self.assertEqual(denied.json()["code"], "FORBIDDEN")

    async def test_non_admin_and_self_reviewer_are_denied(self):
        self.actor = self.applicant
        response = await self.client.get(BASE_PATH)
        self.assertEqual(response.status_code, 403, response.text)

        self.actor = self.reviewer
        self.application.user_id = self.reviewer.id
        await self.session.flush()
        response = await self.client.post(
            f"{BASE_PATH}/{self.application_id}/decision",
            json={"status": "approved", "reason": "Should be denied"},
        )
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(
            await self.session.scalar(
                select(VerificationDecision.id).where(
                    VerificationDecision.application_id == self.application_id
                )
            ),
            None,
        )

    async def test_invalid_and_already_decided_requests_do_not_write_history(self):
        response = await self.client.get(BASE_PATH, params={"unknown_filter": "secret"})
        self.assertEqual(response.status_code, 422, response.text)
        self.assertNotIn("unknown_filter", response.text)

        response = await self.client.post(
            f"{BASE_PATH}/{self.application_id}/decision",
            json={"status": "invalid", "reason": "Decision"},
        )
        self.assertEqual(response.status_code, 422, response.text)
        self.application.status = "approved"
        await self.session.flush()
        response = await self.client.post(
            f"{BASE_PATH}/{self.application_id}/decision",
            json={"status": "rejected", "reason": "Second decision"},
        )
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(
            await self.session.scalar(
                select(VerificationDecision.id).where(
                    VerificationDecision.application_id == self.application_id
                )
            ),
            None,
        )

    async def test_registration_number_mismatch_cannot_be_approved(self):
        self.profile.registration_number = "SLMC-ML48-UPDATED"
        await self.session.flush()

        response = await self.client.post(
            f"{BASE_PATH}/{self.application_id}/decision",
            json={"status": "approved", "reason": "Manually checked"},
        )

        self.assertEqual(response.status_code, 409, response.text)
        await self.session.refresh(self.application)
        await self.session.refresh(self.profile)
        self.assertEqual(self.application.status, "pending")
        self.assertEqual(self.profile.verification_status, "pending")
        self.assertIsNone(
            await self.session.scalar(
                select(UserRole).where(
                    UserRole.user_id == self.applicant_id,
                    UserRole.role_id == self.roles["doctor"],
                )
            )
        )
        self.assertIsNone(
            await self.session.scalar(
                select(VerificationDecision.id).where(
                    VerificationDecision.application_id == self.application_id
                )
            )
        )
        self.assertIsNone(
            await self.session.scalar(
                select(AuditEvent.id).where(
                    AuditEvent.target_id == self.application_id,
                    AuditEvent.action == "verification_application.decided",
                )
            )
        )

    async def test_audit_failure_rolls_back_application_and_history(self):
        request = SimpleNamespace(state=SimpleNamespace(request_id="ml48-pg-audit-failure"))
        with patch.object(
            service,
            "append_event",
            new_callable=AsyncMock,
            side_effect=RuntimeError("synthetic audit failure"),
        ):
            with self.assertRaises(RuntimeError):
                await service.decide_application(
                    self.session,
                    self.reviewer,
                    request,
                    self.application_id,
                    service.VerificationDecisionInput(
                        status="rejected", reason="Synthetic rejection"
                    ),
                )

        await self.session.refresh(self.application)
        self.assertEqual(self.application.status, "pending")
        self.assertEqual(
            await self.session.scalar(
                select(VerificationDecision.id).where(
                    VerificationDecision.application_id == self.application_id
                )
            ),
            None,
        )
