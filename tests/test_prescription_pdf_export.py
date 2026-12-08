"""PDF export rendering checks that do not require a database."""

import json
from datetime import UTC, date, datetime
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
from pypdf import PdfReader
from sqlalchemy.dialects import postgresql

from app.database.session import get_session
from app.main import authentication_error_handler
from app.modules.identity.auth import AuthenticationError, get_current_user
from app.modules.identity.request_limits import require_authenticated_rate_limit
from app.modules.prescriptions import repository, service
from app.modules.prescriptions.pdf_export import (
    LEFT,
    PAGE_WIDTH,
    RIGHT,
    _font_width_points,
    _wrap,
    _wrap_to_width,
    render_prescription_pdf,
)
from app.modules.prescriptions.router import router


def fixture_projection(*, item_count: int = 2, long_text: bool = False):
    prescription_id = uuid4()
    doctor_id = uuid4()
    reviewer_id = uuid4()
    now = datetime(2026, 11, 30, 9, 15, tzinfo=UTC)
    prescription = SimpleNamespace(
        id=prescription_id,
        patient_user_id=uuid4(),
        source="doctor",
        prescriber_user_id=doctor_id,
        claimed_prescriber=None,
        review_status="approved",
        reviewed_by=reviewer_id,
        reviewed_at=now,
        status="active",
        version=3,
        issued_at=now,
        starts_on=date(2026, 11, 30),
        ends_on=date(2026, 12, 30),
        previous_prescription_id=uuid4(),
        original_document_id=None,
        status_reason=None,
        created_at=now,
        updated_at=now,
    )
    items = [
        SimpleNamespace(
            id=uuid4(),
            prescription_id=prescription_id,
            medicine_id=uuid4(),
            medicine_name_snapshot=f"Synthetic medicine {index}",
            strength="500 mg",
            dose_text="One tablet",
            route="Oral",
            frequency="Twice daily",
            duration_days=30,
            instructions=("Take with food. " * 260 if long_text else "Take with food."),
            quantity=Decimal("60.000"),
            quantity_unit="tablet",
            is_prn=False,
            created_at=now,
        )
        for index in range(1, item_count + 1)
    ]
    reviews = [
        SimpleNamespace(
            id=uuid4(),
            reviewer_user_id=reviewer_id,
            outcome="approved",
            notes="Synthetic review note",
            reviewed_at=now,
        )
    ]
    return prescription, items, reviews, doctor_id, reviewer_id


class PrescriptionPdfExportTests(TestCase):
    def render(self, *, item_count: int = 2, long_text: bool = False):
        prescription, items, reviews, doctor_id, reviewer_id = fixture_projection(
            item_count=item_count,
            long_text=long_text,
        )
        content = render_prescription_pdf(
            prescription,
            items,
            reviews,
            issuer_name="Synthetic Doctor",
            reviewer_names={doctor_id: "Synthetic Doctor", reviewer_id: "Synthetic Reviewer"},
        )
        return PdfReader(BytesIO(content)), content

    def test_renders_source_issuer_review_lifecycle_and_all_item_fields(self):
        reader, content = self.render()
        text = "\n".join(page.extract_text() or "" for page in reader.pages)

        self.assertTrue(content.startswith(b"%PDF-"))
        self.assertGreaterEqual(len(reader.pages), 1)
        for expected in (
            "MediLink Prescription",
            "Source: doctor",
            "Issued by: Synthetic Doctor",
            "Review status: approved",
            "Reviewed by: Synthetic Reviewer",
            "Lifecycle status: active",
            "Version: 3",
            "Medicine: Synthetic medicine 1",
            "Strength: 500 mg",
            "Dose: One tablet",
            "Route: Oral",
            "Frequency: Twice daily",
            "Duration (days): 30",
            "Instructions: Take with food.",
            "Quantity: 60.000",
            "Quantity unit: tablet",
            "As needed (PRN): No",
            "Review history",
            "Synthetic Reviewer",
        ):
            with self.subTest(expected=expected):
                self.assertIn(expected, text)
        for field in (
            "Item ID",
            "Prescription ID",
            "Medicine ID",
            "Medicine",
            "Strength",
            "Dose",
            "Route",
            "Frequency",
            "Duration (days)",
            "Instructions",
            "Quantity",
            "Quantity unit",
            "As needed (PRN)",
            "Item created at",
        ):
            with self.subTest(item_field=field):
                self.assertIn(f"{field}:", text)

    def test_long_items_flow_across_pages_without_losing_content(self):
        reader, _ = self.render(item_count=5, long_text=True)
        text = "\n".join(page.extract_text() or "" for page in reader.pages)
        rendered_text = "".join(
            command
            for command in self.rendered_text_commands(reader)
            if not command.startswith("MediLink - Page ")
        )

        self.assertGreater(len(reader.pages), 1)
        self.assertIn("Synthetic medicine 5", text)
        self.assertIn("Take with food.", text)
        self.assertEqual(rendered_text.count("Take with food."), 260 * 5)
        self.assertIn(f"Page {len(reader.pages)} of {len(reader.pages)}", text)
        self.assert_rendered_text_stays_within_margins(reader)

    def test_long_review_notes_wrap_and_preserve_following_item_content(self):
        prescription, items, reviews, doctor_id, reviewer_id = fixture_projection(item_count=1)
        reviews[0].notes = "Synthetic review note " * 180
        content = render_prescription_pdf(
            prescription,
            items,
            reviews,
            issuer_name="Synthetic Doctor",
            reviewer_names={doctor_id: "Synthetic Doctor", reviewer_id: "Synthetic Reviewer"},
        )
        reader = PdfReader(BytesIO(content))
        text = "\n".join(page.extract_text() or "" for page in reader.pages)
        rendered_text = "".join(
            command
            for command in self.rendered_text_commands(reader)
            if not command.startswith("MediLink - Page ")
        )

        self.assertGreater(len(reader.pages), 1)
        self.assertIn("Notes:", text)
        self.assertIn("Prescription items (1)", text)
        self.assertIn("Synthetic medicine 1", text)
        self.assertEqual(
            "".join(rendered_text.split()).count("Syntheticreviewnote"),
            180,
        )
        self.assert_rendered_text_stays_within_margins(reader)

    def test_wide_unbroken_instruction_wraps_within_indented_printable_width(self):
        prescription, items, reviews, doctor_id, reviewer_id = fixture_projection(item_count=1)
        items[0].instructions = "W" * 160
        content = render_prescription_pdf(
            prescription,
            items,
            reviews,
            issuer_name="Synthetic Doctor",
            reviewer_names={doctor_id: "Synthetic Doctor", reviewer_id: "Synthetic Reviewer"},
        )
        reader = PdfReader(BytesIO(content))
        extracted = "\n".join(page.extract_text() or "" for page in reader.pages)
        normalized = "".join(extracted.split())
        available_width = PAGE_WIDTH - LEFT - RIGHT - 12

        self.assertIn("W" * 160, normalized)
        self.assertGreaterEqual(len(reader.pages), 1)
        self.assert_rendered_text_stays_within_margins(reader)
        wrapped = _wrap("W" * 160, font="F1", size=9, indent=12)
        self.assertGreater(len(wrapped), 1)
        self.assertEqual("".join(wrapped), "W" * 160)
        self.assertTrue(
            all(_font_width_points(line, "F1", 9) <= available_width for line in wrapped)
        )

    def test_wrap_respects_exact_font_width_and_narrower_boundary(self):
        value = "WW"
        exact_width = _font_width_points(value, "F2", 12)

        self.assertEqual(
            _wrap_to_width(value, exact_width, font="F2", size=12),
            [value],
        )
        narrower = _wrap_to_width(value, exact_width - 0.01, font="F2", size=12)
        self.assertEqual(narrower, ["W", "W"])
        self.assertTrue(
            all(_font_width_points(line, "F2", 12) <= exact_width - 0.01 for line in narrower)
        )
        just_wider = _wrap_to_width(value, exact_width + 0.01, font="F2", size=12)
        self.assertEqual(just_wider, [value])

    def test_wrap_measures_narrow_and_mixed_width_characters(self):
        narrow_text = "iiiiii"
        wide_text = "WWWWWW"
        self.assertLess(
            _font_width_points(narrow_text, "F1", 9),
            _font_width_points(wide_text, "F1", 9),
        )

        value = "ii ii WWWW ii"
        width = _font_width_points("ii ii WW", "F1", 9)
        wrapped = _wrap_to_width(value, width, font="F1", size=9)

        self.assertEqual("".join(wrapped), value)
        self.assertTrue(all(_font_width_points(line, "F1", 9) <= width for line in wrapped))

    def test_wrap_preserves_spaces_newlines_escapes_and_unicode_placeholders(self):
        value = "  Caf\u00e9 (take) \\\\ daily  \n\nSinhala: \u0d9a"
        wrapped = _wrap(value, font="F1", size=9, indent=12)

        self.assertEqual(
            wrapped,
            ["  Caf\u00e9 (take) \\\\ daily  ", "", "Sinhala: [U+0D9A]"],
        )
        self.assertEqual(wrapped[0], "  Caf\u00e9 (take) \\\\ daily  ")
        self.assertTrue(
            all(
                _font_width_points(line, "F1", 9) <= PAGE_WIDTH - LEFT - RIGHT - 12
                for line in wrapped
            )
        )

    def assert_rendered_text_stays_within_margins(self, reader):
        from pypdf.generic import ContentStream

        for page in reader.pages:
            current_font = "F1"
            current_size = 9
            current_x = LEFT
            operations = ContentStream(page.get_contents(), reader).operations
            for operands, operator in operations:
                if operator == b"Tf":
                    current_font = str(operands[0]).lstrip("/")
                    current_size = int(operands[1])
                elif operator == b"Tm":
                    current_x = float(operands[4])
                elif operator == b"Tj":
                    text = str(operands[0])
                    self.assertGreaterEqual(current_x, LEFT)
                    self.assertLessEqual(
                        current_x + _font_width_points(text, current_font, current_size),
                        PAGE_WIDTH - RIGHT + 0.01,
                        text,
                    )

    def rendered_text_commands(self, reader):
        from pypdf.generic import ContentStream

        return [
            str(operands[0])
            for page in reader.pages
            for operands, operator in ContentStream(page.get_contents(), reader).operations
            if operator == b"Tj"
        ]

    def test_patient_source_is_not_misrepresented_as_doctor_issued(self):
        prescription, items, reviews, _, reviewer_id = fixture_projection(item_count=1)
        prescription.source = "patient"
        prescription.prescriber_user_id = None
        prescription.claimed_prescriber = "Synthetic claimed doctor"
        content = render_prescription_pdf(
            prescription,
            items,
            reviews,
            issuer_name=None,
            reviewer_names={reviewer_id: "Synthetic Reviewer"},
        )
        text = "\n".join(page.extract_text() or "" for page in PdfReader(BytesIO(content)).pages)

        self.assertIn(
            "Added by: Patient (patient supplied; not a doctor-issued prescription)", text
        )
        self.assertIn("Claimed prescriber: Synthetic claimed doctor", text)

    def test_unsupported_unicode_is_preserved_as_codepoint_not_dropped(self):
        prescription, items, reviews, doctor_id, reviewer_id = fixture_projection(item_count=1)
        items[0].instructions = "Sinhala sample \u0d9a"
        content = render_prescription_pdf(
            prescription,
            items,
            reviews,
            issuer_name="Synthetic Doctor",
            reviewer_names={doctor_id: "Synthetic Doctor", reviewer_id: "Synthetic Reviewer"},
        )
        text = "\n".join(page.extract_text() or "" for page in PdfReader(BytesIO(content)).pages)

        self.assertIn("[U+0D9A]", text)

    def test_pdf_escaping_preserves_parentheses_backslashes_and_line_breaks(self):
        prescription, items, reviews, doctor_id, reviewer_id = fixture_projection(item_count=1)
        items[0].instructions = "Take (one) \\ daily\nRepeat if needed\n\nStop"
        content = render_prescription_pdf(
            prescription,
            items,
            reviews,
            issuer_name="Synthetic Doctor",
            reviewer_names={doctor_id: "Synthetic Doctor", reviewer_id: "Synthetic Reviewer"},
        )
        text = "\n".join(page.extract_text() or "" for page in PdfReader(BytesIO(content)).pages)

        self.assertIn("Take (one) \\ daily", text)
        self.assertIn("Repeat if needed", text)
        self.assertIn("Stop", text)


class PrescriptionPdfExportServiceTests(IsolatedAsyncioTestCase):
    async def test_export_uses_current_grant_read_access_and_locked_projection(self):
        prescription, items, reviews, doctor_id, reviewer_id = fixture_projection(item_count=1)
        reviewer = SimpleNamespace(reviewer_user_id=reviewer_id)
        session = SimpleNamespace(
            scalars=AsyncMock(
                side_effect=[
                    SimpleNamespace(all=lambda: items),
                    SimpleNamespace(all=lambda: [reviewer]),
                ]
            ),
            execute=AsyncMock(
                return_value=SimpleNamespace(all=lambda: [(doctor_id, "Synthetic Doctor")])
            ),
        )
        request = SimpleNamespace(state=SimpleNamespace(request_id="synthetic-pdf-test"))
        user = SimpleNamespace(id=doctor_id)

        with (
            patch.object(
                service.repository,
                "lock_prescription_for_read",
                AsyncMock(return_value=prescription),
            ) as lock,
            patch.object(
                service, "require_prescription_access", AsyncMock(return_value="doctor")
            ) as access,
            patch.object(
                service, "render_prescription_pdf", return_value=b"%PDF-synthetic"
            ) as render,
        ):
            result = await service.export_prescription_pdf(
                session=session,
                user=user,
                request=request,
                prescription_id=prescription.id,
            )

        self.assertEqual(result, b"%PDF-synthetic")
        lock.assert_awaited_once_with(session, prescription.id)
        access.assert_awaited_once_with(
            session,
            user=user,
            request=request,
            patient_id=prescription.patient_user_id,
        )
        render.assert_called_once()


class PrescriptionPdfExportRouteTests(TestCase):
    def test_endpoint_returns_downloadable_private_pdf(self):
        app = FastAPI()
        app.add_exception_handler(AuthenticationError, authentication_error_handler)
        app.include_router(router, prefix="/api/v1")
        app.dependency_overrides[get_session] = lambda: None
        app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=uuid4())
        app.dependency_overrides[require_authenticated_rate_limit] = lambda: None
        prescription_id = uuid4()

        with (
            TestClient(app) as client,
            patch.object(
                service,
                "export_prescription_pdf",
                AsyncMock(return_value=b"%PDF-synthetic"),
            ),
        ):
            response = client.get(f"/api/v1/prescriptions/{prescription_id}/pdf")
            invalid_query = client.get(
                f"/api/v1/prescriptions/{prescription_id}/pdf?unexpected=true"
            )

        operation = app.openapi()["paths"]["/api/v1/prescriptions/{prescription_id}/pdf"]["get"]
        contract = json.loads(
            Path("docs/reference-contract/03_OPENAPI.json").read_text(encoding="utf-8")
        )
        contract_operation = contract["paths"]["/api/v1/prescriptions/{prescription_id}/pdf"]["get"]
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["content-type"], "application/pdf")
        self.assertEqual(
            response.headers["content-disposition"],
            f'attachment; filename="prescription-{prescription_id}.pdf"',
        )
        self.assertEqual(response.headers["cache-control"], "private, no-store")
        self.assertEqual(response.headers["x-content-type-options"], "nosniff")
        self.assertEqual(response.content, b"%PDF-synthetic")
        self.assertEqual(invalid_query.status_code, 422)
        self.assertEqual(invalid_query.json()["code"], "VALIDATION_ERROR")
        self.assertEqual(operation["operationId"], "medilink_058")
        self.assertEqual(
            operation["responses"]["200"]["content"]["application/pdf"]["schema"],
            {"type": "string", "format": "binary"},
        )
        self.assertEqual(
            set(operation["responses"]["200"]["headers"]),
            {"Content-Disposition", "Cache-Control", "X-Content-Type-Options"},
        )
        self.assertNotIn("400", operation["responses"])
        self.assertEqual(
            set(contract_operation["responses"]),
            set(operation["responses"]),
        )
        self.assertEqual(
            contract_operation["responses"]["200"]["content"],
            operation["responses"]["200"]["content"],
        )


class PrescriptionPdfReadLockTests(IsolatedAsyncioTestCase):
    async def test_export_projection_uses_a_postgres_shared_parent_lock(self):
        session = SimpleNamespace(scalar=AsyncMock(return_value=None))

        await repository.lock_prescription_for_read(session, uuid4())

        statement = session.scalar.await_args.args[0]
        sql = str(statement.compile(dialect=postgresql.dialect()))
        self.assertIn("FOR SHARE", sql)
