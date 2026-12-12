"""ML-171 PDF authorization, lifecycle, and persistence checks on PostgreSQL."""

import os
import re
from datetime import UTC, date, datetime, timedelta
from io import BytesIO
from pathlib import Path
from unittest import IsolatedAsyncioTestCase, skipUnless
from unittest.mock import AsyncMock, patch
from urllib.parse import urlsplit
from uuid import uuid4

from alembic.config import Config
from alembic.script import ScriptDirectory
from httpx import ASGITransport, AsyncClient
from pypdf import PdfReader
from pypdf.generic import ContentStream
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.database.session import get_session
from app.main import app
from app.modules.audit.models import AuditEvent
from app.modules.consent.models import AccessGrant, GrantCategory
from app.modules.consultations.models import Consultation
from app.modules.documents.models import Document
from app.modules.identity.auth import get_current_user
from app.modules.identity.models import Role, User, UserRole
from app.modules.identity.request_limits import require_authenticated_rate_limit
from app.modules.prescriptions.core_models import Prescription, PrescriptionItem
from app.modules.prescriptions.pdf_export import LEFT, PAGE_WIDTH, RIGHT, _font_width_points
from app.modules.prescriptions.review_models import PrescriptionReview
from app.modules.profiles.models import PatientProfile, ProfessionalProfile
from tests.fixtures import approved_doctor_organization

URL = os.getenv("ML171_TEST_DATABASE_URL")
EXPECTED_DATABASE = "medilink_ml171_test"


@skipUnless(URL, "Set ML171_TEST_DATABASE_URL to the local dedicated PostgreSQL test database")
class PrescriptionPdfExportPostgresTests(IsolatedAsyncioTestCase):
    def setUp(self):
        parsed = urlsplit(URL)
        if parsed.scheme not in {"postgresql+asyncpg", "postgresql"}:
            raise RuntimeError("ML171_TEST_DATABASE_URL must use PostgreSQL.")
        if parsed.hostname not in {"localhost", "127.0.0.1", "::1"}:
            raise RuntimeError("ML171_TEST_DATABASE_URL must point to local PostgreSQL.")
        if parsed.path.removeprefix("/") != EXPECTED_DATABASE:
            raise RuntimeError(f"Refusing to run ML-171 tests outside {EXPECTED_DATABASE}.")

    async def asyncSetUp(self):
        self.engine = create_async_engine(URL, hide_parameters=True)
        self.addAsyncCleanup(self.engine.dispose)
        self.connection = await self.engine.connect()
        self.addAsyncCleanup(self.connection.close)
        self.transaction = await self.connection.begin()
        self.addAsyncCleanup(self.transaction.rollback)
        self.assertEqual(
            await self.connection.scalar(text("SELECT current_database()")),
            EXPECTED_DATABASE,
        )
        self.assertEqual(
            await self.connection.scalar(text("SELECT version_num FROM alembic_version")),
            ScriptDirectory.from_config(Config("alembic.ini")).get_current_head(),
        )
        self.session_factory = async_sessionmaker(
            bind=self.connection,
            class_=AsyncSession,
            expire_on_commit=False,
            join_transaction_mode="create_savepoint",
        )
        async with self.session_factory() as session:
            self.patient = await self.create_user(session, "patient")
            self.other_patient = await self.create_user(session, "patient")
            self.doctor = await self.create_user(session, "doctor", verified=True)
            self.unverified_doctor = await self.create_user(session, "doctor", verified=False)
            self.no_grant_doctor = await self.create_user(session, "doctor", verified=True)
            now = datetime.now(UTC)
            organization_id = await approved_doctor_organization(session, self.doctor.id)
            self.grant = AccessGrant(
                organization_id=organization_id,
                patient_user_id=self.patient.id,
                professional_user_id=self.doctor.id,
                status="active",
                allow_consultation=True,
                starts_at=now - timedelta(hours=1),
                expires_at=now + timedelta(days=1),
            )
            session.add(self.grant)
            await session.flush()
            session.add(GrantCategory(grant_id=self.grant.id, category="prescriptions"))
            self.consultation = Consultation(
                organization_id=organization_id,
                patient_user_id=self.patient.id,
                doctor_user_id=self.doctor.id,
                grant_id=self.grant.id,
                started_at=now - timedelta(minutes=30),
            )
            session.add(self.consultation)
            await session.commit()

        self.actor = self.doctor

        async def session_override():
            async with self.session_factory() as session:
                yield session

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
        self.path = "/api/v1/prescriptions"
        self.prescription_id = None

    async def create_user(self, session, role_code, *, verified=None):
        role = await session.scalar(select(Role).where(Role.code == role_code))
        if role is None:
            role = Role(code=role_code, label=f"ML-171 {role_code} {uuid4()}")
            session.add(role)
            await session.flush()
        user = User(
            firebase_uid=f"ml171-{role_code}-{uuid4()}",
            display_name=f"Synthetic ML-171 {role_code}",
            status="active",
        )
        session.add(user)
        await session.flush()
        session.add(UserRole(user_id=user.id, role_id=role.id))
        if role_code == "patient":
            session.add(
                PatientProfile(
                    user_id=user.id,
                    date_of_birth=date(1990, 1, 1),
                    sex="female",
                )
            )
        elif verified is not None:
            session.add(
                ProfessionalProfile(
                    user_id=user.id,
                    role="doctor",
                    doctor_reference=f"ML171-{uuid4()}",
                    verification_status="approved" if verified else "not_submitted",
                )
            )
        await session.flush()
        return user

    async def request(self, method, path, **kwargs):
        response = await self.client.request(method, path, **kwargs)
        return response

    async def test_doctor_issue_export_lifecycle_and_authorization(self):
        payload = {
            "consultation_id": str(self.consultation.id),
            "starts_on": date.today().isoformat(),
            "ends_on": (date.today() + timedelta(days=29)).isoformat(),
            "items": [
                {
                    "medicine_name_snapshot": "Synthetic medicine one",
                    "dose_text": "One tablet",
                    "route": "Oral",
                    "frequency": "Twice daily",
                    "duration_days": 30,
                    "instructions": "W" * 160,
                    "quantity": "60",
                    "quantity_unit": "tablet",
                    "is_prn": False,
                },
                {
                    "medicine_name_snapshot": "Synthetic medicine two",
                    "dose_text": "Five mL",
                    "route": "Oral",
                    "frequency": "Once daily",
                    "duration_days": 10,
                    "instructions": "Take with food. " + "Synthetic long instruction " * 25,
                    "quantity": "50",
                    "quantity_unit": "mL",
                    "is_prn": True,
                },
            ],
        }
        draft = await self.request(
            "POST",
            f"/api/v1/patients/{self.patient.id}/prescriptions",
            json=payload,
        )
        self.assertEqual(draft.status_code, 201, draft.text)
        predecessor_id = draft.json()["prescription"]["id"]
        issue = await self.request("POST", f"{self.path}/{predecessor_id}/issue")
        self.assertEqual(issue.status_code, 200, issue.text)
        self.assertEqual(issue.json()["prescription"]["version"], 2)

        corrected_payload = {
            **payload,
            "reason": "Synthetic ML-171 version update",
            "items": [
                {**payload["items"][0], "dose_text": "Half tablet"},
                payload["items"][1],
            ],
        }
        linked_draft = await self.request(
            "POST",
            f"{self.path}/{predecessor_id}/versions",
            json=corrected_payload,
        )
        self.assertEqual(linked_draft.status_code, 201, linked_draft.text)
        current_id = linked_draft.json()["prescription"]["id"]
        self.assertEqual(
            linked_draft.json()["prescription"]["previous_prescription_id"],
            predecessor_id,
        )
        self.assertEqual(linked_draft.json()["prescription"]["status"], "draft")
        current_issue = await self.request("POST", f"{self.path}/{current_id}/issue")
        self.assertEqual(current_issue.status_code, 200, current_issue.text)
        self.assertEqual(current_issue.json()["prescription"]["version"], 2)
        self.assertEqual(current_issue.json()["prescription"]["status"], "active")
        self.prescription_id = current_id

        # Current grant still permits read access after consultation ends or
        # consultation permission is withdrawn.
        async with self.session_factory() as session:
            consultation = await session.get(Consultation, self.consultation.id)
            consultation.ended_at = datetime.now(UTC)
            grant = await session.get(AccessGrant, self.grant.id)
            grant.allow_consultation = False
            predecessor = await session.get(Prescription, predecessor_id)
            self.assertEqual(predecessor.status, "superseded")
            self.assertEqual(predecessor.version, 3)
            await session.commit()

        before = await self.snapshot_counts()
        async with self.session_factory() as session:
            current_items = list(
                (
                    await session.scalars(
                        select(PrescriptionItem)
                        .where(PrescriptionItem.prescription_id == self.prescription_id)
                        .order_by(PrescriptionItem.created_at, PrescriptionItem.id)
                    )
                ).all()
            )
        for actor in (self.patient, self.doctor):
            self.actor = actor
            if actor is self.patient:
                with patch("app.main.record_api_request", new=AsyncMock()) as audit_record:
                    response = await self.request("GET", f"{self.path}/{self.prescription_id}/pdf")
                audit_record.assert_awaited_once()
                audited_request, audited_response = audit_record.await_args.args
                self.assertEqual(
                    audited_request.scope["route"].path,
                    "/prescriptions/{prescription_id}/pdf",
                )
                self.assertEqual(audited_response.status_code, 200)
            else:
                response = await self.request("GET", f"{self.path}/{self.prescription_id}/pdf")
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.headers["content-type"], "application/pdf")
            self.assertEqual(
                response.headers["content-disposition"],
                f'attachment; filename="prescription-{self.prescription_id}.pdf"',
            )
            self.assertEqual(response.headers["cache-control"], "private, no-store")
            self.assertTrue(response.headers.get("x-request-id"))
            self.assertTrue(response.content.startswith(b"%PDF-"))
            visual_evidence_path = os.getenv("ML274_PDF_VISUAL_EVIDENCE_PATH")
            if visual_evidence_path and actor is self.patient:
                Path(visual_evidence_path).write_bytes(response.content)
            reader = PdfReader(BytesIO(response.content))
            content = "\n".join(page.extract_text() or "" for page in reader.pages)
            without_page_footers = re.sub(r"MediLink - Page \d+ of \d+", "", content)
            normalized_content = " ".join(without_page_footers.split())
            rendered_commands = [
                str(operands[0])
                for page in reader.pages
                for operands, operator in ContentStream(page.get_contents(), reader).operations
                if operator == b"Tj" and not str(operands[0]).startswith("MediLink - Page ")
            ]
            normalized_pdf_stream = "".join("".join(rendered_commands).split())
            for expected in (
                "Source: doctor",
                "Issued by: Synthetic ML-171 doctor",
                "Lifecycle status: active",
                "Review status: not_reviewed",
                "Version: 2",
                f"Previous prescription ID: {predecessor_id}",
                "Synthetic medicine one",
                "Synthetic medicine two",
                "Dose: Half tablet",
                "Take with food",
                "Reviewed by: Not recorded",
            ):
                self.assertIn(expected, content)
            for item in current_items:
                for expected_field in (
                    f"Item ID: {item.id}",
                    f"Prescription ID: {item.prescription_id}",
                    f"Medicine ID: {item.medicine_id or 'Not recorded'}",
                    f"Medicine: {item.medicine_name_snapshot}",
                    f"Dose: {item.dose_text}",
                    f"Route: {item.route or 'Not recorded'}",
                    f"Frequency: {item.frequency}",
                    f"Duration (days): {item.duration_days}",
                    f"Quantity: {item.quantity}",
                    f"Quantity unit: {item.quantity_unit}",
                    f"As needed (PRN): {'Yes' if item.is_prn else 'No'}",
                    f"Item created at: {item.created_at.isoformat()}",
                ):
                    self.assertIn(" ".join(expected_field.split()), normalized_content)
                self.assertIn(
                    "".join(f"Instructions: {item.instructions}".split()),
                    normalized_pdf_stream,
                )
            self.assertIn("W" * 160, normalized_pdf_stream)
            self.assert_pdf_text_stays_within_margins(reader)
        self.assertEqual(before, await self.snapshot_counts())

        self.actor = self.other_patient
        with patch("app.main.record_api_request", new=AsyncMock()) as audit_record:
            denied = await self.request("GET", f"{self.path}/{self.prescription_id}/pdf")
        self.assertEqual(denied.status_code, 404)
        audit_record.assert_awaited_once()
        audited_request, audited_response = audit_record.await_args.args
        self.assertTrue(audited_request.state.audit_access_denied)
        self.assertEqual(audited_response.status_code, 404)
        self.actor = self.unverified_doctor
        denied = await self.request("GET", f"{self.path}/{self.prescription_id}/pdf")
        self.assertEqual(denied.status_code, 403)
        self.actor = self.no_grant_doctor
        denied = await self.request("GET", f"{self.path}/{self.prescription_id}/pdf")
        self.assertEqual(denied.status_code, 404)
        self.actor = self.doctor
        missing = await self.request("GET", f"{self.path}/{uuid4()}/pdf")
        self.assertEqual(missing.status_code, 404)
        invalid = await self.request("GET", f"{self.path}/invalid/pdf")
        self.assertEqual(invalid.status_code, 422)

        async with self.session_factory() as session:
            grant = await session.get(AccessGrant, self.grant.id)
            grant.revoked_at = datetime.now(UTC)
            grant.status = "revoked"
            await session.commit()
        denied = await self.request("GET", f"{self.path}/{self.prescription_id}/pdf")
        self.assertEqual(denied.status_code, 404)

        async with self.session_factory() as session:
            grant = await session.get(AccessGrant, self.grant.id)
            grant.revoked_at = None
            grant.status = "active"
            grant.expires_at = datetime.now(UTC) - timedelta(minutes=1)
            await session.commit()
        denied = await self.request("GET", f"{self.path}/{self.prescription_id}/pdf")
        self.assertEqual(denied.status_code, 404)

    def assert_pdf_text_stays_within_margins(self, reader):
        for page in reader.pages:
            font = "F1"
            size = 9
            x = LEFT
            for operands, operator in ContentStream(page.get_contents(), reader).operations:
                if operator == b"Tf":
                    font = str(operands[0]).lstrip("/")
                    size = int(operands[1])
                elif operator == b"Tm":
                    x = float(operands[4])
                elif operator == b"Tj":
                    self.assertGreaterEqual(x, LEFT)
                    self.assertLessEqual(
                        x + _font_width_points(str(operands[0]), font, size),
                        PAGE_WIDTH - RIGHT + 0.01,
                    )

    async def snapshot_counts(self):
        async with self.session_factory() as session:
            return (
                await session.scalar(
                    select(func.count())
                    .select_from(Prescription)
                    .where(Prescription.id == self.prescription_id)
                ),
                await session.scalar(
                    select(func.count())
                    .select_from(PrescriptionItem)
                    .where(PrescriptionItem.prescription_id == self.prescription_id)
                ),
                await session.scalar(
                    select(func.count())
                    .select_from(PrescriptionReview)
                    .where(PrescriptionReview.prescription_id == self.prescription_id)
                ),
                await session.scalar(
                    select(func.count())
                    .select_from(AuditEvent)
                    .where(AuditEvent.target_id == self.prescription_id)
                ),
                await session.scalar(select(func.count()).select_from(Document)),
                await session.scalar(
                    select(Prescription.version).where(Prescription.id == self.prescription_id)
                ),
            )
