"""Deterministic synthetic prescription and laboratory document fixtures."""

from __future__ import annotations

import io
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from PIL import Image, ImageDraw

if TYPE_CHECKING:
    from app.database.seeding.profiles import SeedProfile


@dataclass(frozen=True)
class DocumentAsset:
    filename: str
    media_type: str
    content: bytes


def _safe_text(value: str) -> str:
    return value.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _pdf(lines: list[str]) -> bytes:
    operations = ["BT", "/F1 18 Tf", "50 790 Td"]
    for index, line in enumerate(lines):
        if index:
            operations.append("0 -30 Td")
        operations.append(f"({_safe_text(line)}) Tj")
    operations.append("ET")
    stream = "\n".join(operations).encode("ascii")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 842] /Resources << "
        b"/Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length "
        + str(len(stream)).encode("ascii")
        + b" >>\nstream\n"
        + stream
        + b"\nendstream",
    ]
    output = bytearray(b"%PDF-1.4\n% MediLink SYNTHETIC TEST DATA\n")
    offsets = [0]
    for number, item in enumerate(objects, start=1):
        offsets.append(len(output))
        output.extend(f"{number} 0 obj\n".encode("ascii"))
        output.extend(item)
        output.extend(b"\nendobj\n")
    xref = len(output)
    output.extend(f"xref\n0 {len(offsets)}\n".encode("ascii"))
    output.extend(b"0000000000 65535 f \n")
    for offset in offsets[1:]:
        output.extend(f"{offset:010d} 00000 n \n".encode("ascii"))
    output.extend(
        f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode(
            "ascii"
        )
    )
    return bytes(output)


def _image(lines: list[str], format_name: str) -> bytes:
    image = Image.new("RGB", (900, 1200), "white")
    draw = ImageDraw.Draw(image)
    draw.rectangle((24, 24, 876, 1176), outline=(20, 80, 120), width=4)
    y = 60
    for line in lines:
        draw.text((64, y), line, fill=(25, 45, 65))
        y += 58
    image.info.clear()
    output = io.BytesIO()
    if format_name == "JPEG":
        image.save(output, format="JPEG", quality=82, optimize=False, progressive=False)
    else:
        image.save(output, format="PNG", optimize=False)
    return output.getvalue()


def _format_for(scenario: str, kind: str) -> str:
    match = re.search(r"(\d+)$", scenario)
    index = int(match.group(1)) if match else 0
    offset = 1 if kind == "report" else 0
    return ("png", "jpeg", "pdf")[(index + offset) % 3]


def make_asset(profile: str, scenario: str, kind: str) -> DocumentAsset:
    """Create a deterministic valid file with visible fictional test text."""
    if kind == "report":
        lines = [
            "MEDILINK SYNTHETIC TEST DATA",
            "FICTIONAL LABORATORY REPORT",
            f"Reference: {profile.upper()}-{scenario[-4:]}",
            "Patient: Synthetic Test Patient",
            "Glucose: 5.4 mmol/L (sample value)",
            "Not a real medical record or clinical result.",
        ]
        stem = "synthetic-laboratory-report"
    elif kind == "prescription":
        lines = [
            "MEDILINK SYNTHETIC TEST DATA",
            "FICTIONAL PRESCRIPTION OCR FIXTURE",
            f"Reference: {profile.upper()}-{scenario[-4:]}",
            "Medicine: Sample tablet 100 mg",
            "Instructions: One sample tablet each day.",
            "Not a real prescription or medical advice.",
        ]
        stem = "synthetic-prescription"
    elif kind == "verification":
        lines = [
            "MEDILINK SYNTHETIC TEST DATA",
            "FICTIONAL PROFESSIONAL VERIFICATION SAMPLE",
            f"Reference: {profile.upper()}-{scenario[-4:]}",
            "No real registration or qualification details.",
            "This document is not an official credential.",
        ]
        stem = "synthetic-verification-evidence"
    else:
        raise ValueError("Unsupported synthetic document kind")
    format_name = _format_for(scenario, kind)
    if format_name == "pdf":
        extension, media_type = "pdf", "application/pdf"
        content = _pdf(lines)
    else:
        extension = format_name
        media_type = "image/jpeg" if format_name == "jpeg" else "image/png"
        content = _image(lines, "JPEG" if format_name == "jpeg" else "PNG")
    return DocumentAsset(f"{stem}-{scenario[-4:]}.{extension}", media_type, content)


def make_negative_assets() -> dict[str, DocumentAsset]:
    """Return in-memory invalid upload fixtures without writing files to storage."""
    valid_png = _image(["MEDILINK SYNTHETIC TEST DATA"], "PNG")
    valid_pdf = _pdf(["MEDILINK SYNTHETIC TEST DATA", "Invalid truncated PDF test fixture"])
    return {
        "truncated_png": DocumentAsset(
            "synthetic-negative-truncated.png", "image/png", valid_png[:24]
        ),
        "mime_mismatch": DocumentAsset(
            "synthetic-negative-mime-mismatch.pdf", "application/pdf", valid_png
        ),
        "truncated_pdf": DocumentAsset(
            "synthetic-negative-truncated.pdf", "application/pdf", valid_pdf[:64]
        ),
        "unsupported_binary": DocumentAsset(
            "synthetic-negative-unsupported.exe", "application/octet-stream", b"SYNTHETIC"
        ),
    }


def planned_assets(profile: SeedProfile) -> dict[str, DocumentAsset]:
    """Return every deterministic private file required for an apply command."""
    from app.database.seed_synthetic_journeys import demo_id
    from app.database.seeding.identifiers import seed_id

    assets = {}
    for index in range(profile.patient_count):
        scenario = f"{profile.name}:{index:04d}"
        report = make_asset(profile.name, scenario, "report")
        prescription = make_asset(profile.name, scenario, "prescription")
        assets[demo_id("report-document", scenario=scenario).hex] = report
        assets[demo_id("ocr-document", scenario=scenario).hex] = prescription
        for report_index in range(profile.extra_reports_per_patient):
            report_scenario = f"{scenario}:report:{report_index:02d}"
            key = seed_id(profile.name, "document", f"{scenario}:report:{report_index:02d}").hex
            assets[key] = make_asset(profile.name, report_scenario, "report")
        for retry_index in range(profile.extra_ocr_jobs_per_patient):
            retry_scenario = f"{scenario}:retry:{retry_index:04d}"
            key = seed_id(profile.name, "document", f"{scenario}:ocr-retry:{retry_index:04d}").hex
            assets[key] = make_asset(profile.name, retry_scenario, "prescription")
    for index in range(profile.application_count):
        scenario = f"{profile.name}:{index:04d}"
        key = seed_id(profile.name, "verification-document", f"{index:04d}").hex
        assets[key] = make_asset(profile.name, scenario, "verification")
    return assets
