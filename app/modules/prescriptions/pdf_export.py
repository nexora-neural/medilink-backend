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
from typing import Any
from unicodedata import category
from uuid import UUID

from pypdf import PdfWriter
from pypdf._codecs.core_font_metrics import CORE_FONT_METRICS
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

PAGE_WIDTH = 612
PAGE_HEIGHT = 792
LEFT = 48
RIGHT = 48
TOP = 54
BOTTOM = 48
_PDF_FONT_NAMES = {"F1": "Helvetica", "F2": "Helvetica-Bold"}
_PDF_FONT_WIDTHS = {
    font: CORE_FONT_METRICS[name].character_widths for font, name in _PDF_FONT_NAMES.items()
}
_PDF_FONT_FALLBACK_WIDTHS = {
    font: max(widths.values()) for font, widths in _PDF_FONT_WIDTHS.items()
}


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


def _font_width_points(value: str, font: str, size: int) -> float:
    """Measure display text using the same WinAnsi core-font metrics as the PDF."""
    character_widths = _PDF_FONT_WIDTHS[font]
    # Unsupported input has already been converted to ASCII code-point notation.
    # The conservative fallback avoids under-measuring any unexpected glyph.
    fallback_width = _PDF_FONT_FALLBACK_WIDTHS[font]
    return sum(character_widths.get(character, fallback_width) for character in value) * size / 1000


def _wrap_to_width(value: str, available_width: float, *, font: str, size: int) -> list[str]:
    """Wrap display text by measured glyph widths without discarding whitespace."""
    normalized = value.replace("\r\n", "\n").replace("\r", "\n")
    lines: list[str] = []
    for source_paragraph in normalized.split("\n"):
        paragraph = _winansi_display(source_paragraph)
        if not paragraph:
            lines.append("")
            continue

        character_widths = [_font_width_points(character, font, size) for character in paragraph]
        start = 0
        while start < len(paragraph):
            used_width = 0.0
            fit_end = start
            last_space = -1
            for index in range(start, len(paragraph)):
                character_width = character_widths[index]
                if fit_end > start and used_width + character_width > available_width:
                    break
                if character_width > available_width:
                    raise ValueError("Printable width is too narrow for the selected PDF font.")
                fit_end = index + 1
                used_width += character_width
                if paragraph[index].isspace():
                    last_space = index

            if fit_end == len(paragraph):
                lines.append(paragraph[start:])
                break

            break_at = last_space + 1 if last_space >= start else fit_end
            lines.append(paragraph[start:break_at])
            start = break_at
    return lines or [""]


def _wrap(value: str, *, font: str, size: int, indent: int) -> list[str]:
    """Wrap text to the printable width left after its margin and indentation."""
    available_width = PAGE_WIDTH - LEFT - RIGHT - indent
    return _wrap_to_width(value, available_width, font=font, size=size)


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
        lines.append((content, "F1", 9, indent))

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

    # Apply one width-aware pass to every dynamic and static text line before
    # pagination so font size and indentation are both included in the limit.
    layout_lines: list[tuple[str, str, int, int]] = []
    for text, font, size, indent in lines:
        layout_lines.extend(
            (line, font, size, indent) for line in _wrap(text, font=font, size=size, indent=indent)
        )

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
    for line in layout_lines:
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
                    f"BT /{font} {size} Tf 1 0 0 1 {LEFT + indent} {y} Tm ({escaped_text}) Tj ET"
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
