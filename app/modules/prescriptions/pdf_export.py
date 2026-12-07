"""Small dependency-free PDF renderer for authorized prescription exports.

The renderer uses the standard Helvetica PDF font so the API does not need a
second document-generation dependency. Characters outside WinAnsi are shown as
their explicit Unicode code point (for example ``[U+0E80]``) to preserve the
source value rather than silently dropping unsupported glyphs.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from io import BytesIO
from textwrap import wrap
from typing import Any
from unicodedata import category
from uuid import UUID

from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

PAGE_WIDTH = 612
PAGE_HEIGHT = 792
LEFT = 48
RIGHT = 48
TOP = 54
BOTTOM = 48
BODY_WIDTH_CHARS = 88


def _value(value: Any) -> str:
    if value is None:
        return "Not recorded"
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, bool):
        return "Yes" if value else "No"
    return str(value)


def _pdf_text(value: str) -> bytes:
    """Escape text already converted to the PDF's WinAnsi character set."""
    escaped = value.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    return escaped.encode("cp1252")


def _winansi_display(value: str) -> str:
    """Preserve non-WinAnsi data as readable, explicit Unicode code points."""
    rendered = []
    for character in value:
        if category(character) == "Cc":
            rendered.append(f"[U+{ord(character):04X}]")
            continue
        try:
            character.encode("cp1252")
        except UnicodeEncodeError:
            rendered.append(f"[U+{ord(character):04X}]")
        else:
            rendered.append(character)
    return "".join(rendered)


def _wrap(value: str, width: int = BODY_WIDTH_CHARS) -> list[str]:
    normalized = _winansi_display(value.replace("\r\n", "\n").replace("\r", "\n"))
    lines: list[str] = []
    for paragraph in normalized.split("\n"):
        if not paragraph:
            lines.append("")
        else:
            lines.extend(
                wrap(paragraph, width=width, break_long_words=True, break_on_hyphens=False)
            )
    return lines or [""]


def render_prescription_pdf(
    prescription: Any,
    items: list[Any],
    reviews: list[Any],
    *,
    issuer_name: str | None,
    reviewer_names: dict[UUID, str],
) -> bytes:
    """Render the current prescription projection into a printable PDF."""
    lines: list[tuple[str, str, int, int]] = []

    def heading(text: str) -> None:
        if lines and lines[-1][0]:
            lines.append(("", "F1", 9, 0))
        lines.append((text, "F2", 12, 0))

    def field(label: str, value: Any, *, indent: int = 0) -> None:
        content = f"{label}: {_value(value)}"
        lines.extend((line, "F1", 9, indent) for line in _wrap(content))

    lines.append(("MediLink Prescription", "F2", 18, 0))
    lines.append(("Generated from the current authorized prescription record", "F1", 9, 0))
    lines.append(("", "F1", 9, 0))
    heading("Prescription")
    field("Prescription ID", prescription.id)
    field("Patient ID", prescription.patient_user_id)
    field("Source", prescription.source)
    if prescription.source == "doctor":
        field(
            "Issued by",
            issuer_name or prescription.prescriber_user_id or prescription.claimed_prescriber,
        )
        field("Issuer account ID", prescription.prescriber_user_id)
    elif prescription.source == "patient":
        field("Added by", "Patient (patient supplied; not a doctor-issued prescription)")
        field("Claimed prescriber", prescription.claimed_prescriber)
    else:
        field("External issuer", prescription.claimed_prescriber)
    field("Review status", prescription.review_status)
    reviewed_name = (
        reviewer_names.get(prescription.reviewed_by, str(prescription.reviewed_by))
        if prescription.reviewed_by
        else None
    )
    field("Reviewed by", reviewed_name)
    field("Reviewed by account ID", prescription.reviewed_by)
    field("Reviewed at", prescription.reviewed_at)
    field("Lifecycle status", prescription.status)
    field("Version", prescription.version)
    field("Issued at", prescription.issued_at)
    field("Starts on", prescription.starts_on)
    field("Ends on", prescription.ends_on)
    field("Previous prescription ID", prescription.previous_prescription_id)
    field("Source document ID", prescription.original_document_id)
    field("Status reason", prescription.status_reason)
    field("Created at", prescription.created_at)
    field("Last updated at", prescription.updated_at)

    if reviews:
        heading("Review history")
        for index, review in enumerate(reviews, start=1):
            lines.append((f"Review {index}", "F2", 10, 0))
            field("Review record ID", review.id, indent=12)
            field("Outcome", review.outcome, indent=12)
            field(
                "Reviewer",
                reviewer_names.get(review.reviewer_user_id, str(review.reviewer_user_id)),
                indent=12,
            )
            field("Reviewer account ID", review.reviewer_user_id, indent=12)
            field("Notes", review.notes, indent=12)
            field("Reviewed at", review.reviewed_at, indent=12)

    heading(f"Prescription items ({len(items)})")
    if not items:
        lines.append(("No items recorded.", "F1", 9, 0))
    for index, item in enumerate(items, start=1):
        if index > 1:
            lines.append(("", "F1", 9, 0))
        lines.append((f"Item {index}", "F2", 10, 0))
        field("Item ID", item.id, indent=12)
        field("Prescription ID", item.prescription_id, indent=12)
        field("Medicine ID", item.medicine_id, indent=12)
        field("Medicine", item.medicine_name_snapshot, indent=12)
        field("Strength", getattr(item, "strength", None), indent=12)
        field("Dose", item.dose_text, indent=12)
        field("Route", item.route, indent=12)
        field("Frequency", item.frequency, indent=12)
        field("Duration (days)", item.duration_days, indent=12)
        field("Instructions", item.instructions, indent=12)
        field("Quantity", item.quantity, indent=12)
        field("Quantity unit", item.quantity_unit, indent=12)
        field("As needed (PRN)", item.is_prn, indent=12)
        field("Item created at", item.created_at, indent=12)

    writer = PdfWriter()
    writer.add_metadata(
        {"/Title": f"MediLink Prescription {prescription.id}", "/Producer": "MediLink"}
    )
    font_regular = writer._add_object(
        DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
                NameObject("/Encoding"): NameObject("/WinAnsiEncoding"),
            }
        )
    )
    font_bold = writer._add_object(
        DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica-Bold"),
                NameObject("/Encoding"): NameObject("/WinAnsiEncoding"),
            }
        )
    )

    pages: list[list[tuple[str, str, int, int]]] = [[]]
    y = PAGE_HEIGHT - TOP
    for line in lines:
        leading = max(line[2] + 4, 13)
        if y - leading < BOTTOM:
            pages.append([])
            y = PAGE_HEIGHT - TOP
        pages[-1].append(line)
        y -= leading

    for page_number, page_lines in enumerate(pages, start=1):
        page = writer.add_blank_page(width=PAGE_WIDTH, height=PAGE_HEIGHT)
        page[NameObject("/Resources")] = DictionaryObject(
            {
                NameObject("/Font"): DictionaryObject(
                    {NameObject("/F1"): font_regular, NameObject("/F2"): font_bold}
                )
            }
        )
        rule_y = PAGE_HEIGHT - 28
        commands = [
            "q",
            "0.08 0.25 0.40 RG",
            "1 w",
            f"{LEFT} {rule_y} m {PAGE_WIDTH - RIGHT} {rule_y} l S",
            "Q",
        ]
        y = PAGE_HEIGHT - TOP
        for text, font, size, indent in page_lines:
            leading = max(size + 4, 13)
            if text:
                escaped_text = _pdf_text(text).decode("cp1252")
                commands.append(
                    f"BT /{font} {size} Tf 1 0 0 1 {LEFT + indent} {y} Tm "
                    f"({escaped_text}) Tj ET"
                )
            y -= leading
        footer = f"MediLink - Page {page_number} of {len(pages)}"
        commands.append(f"BT /F1 8 Tf 1 0 0 1 {LEFT} 28 Tm ({footer}) Tj ET")
        stream = DecodedStreamObject()
        stream.set_data("\n".join(commands).encode("cp1252"))
        page[NameObject("/Contents")] = writer._add_object(stream)

    output = BytesIO()
    writer.write(output)
    return output.getvalue()
