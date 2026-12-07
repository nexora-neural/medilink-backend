"""Synthetic document fixtures are readable and malformed fixtures stay in memory."""

from io import BytesIO

import pytest
from PIL import Image, UnidentifiedImageError
from pypdf import PdfReader
from pypdf.errors import PdfReadError

from app.database.seeding.assets import make_asset, make_negative_assets


@pytest.mark.parametrize(
    ("kind", "scenario", "expected_format"),
    [
        ("report", "demo:0002", "PNG"),
        ("prescription", "demo:0002", "PDF"),
        ("verification", "demo:0001", "JPEG"),
    ],
)
def test_generated_assets_are_readable(kind, scenario, expected_format):
    asset = make_asset("demo", scenario, kind)

    if expected_format == "PDF":
        reader = PdfReader(BytesIO(asset.content))
        assert len(reader.pages) == 1
        assert "SYNTHETIC TEST DATA" in reader.pages[0].extract_text()
    else:
        with Image.open(BytesIO(asset.content)) as image:
            image.verify()
        assert asset.media_type == f"image/{expected_format.lower()}"


def test_negative_document_fixtures_are_rejected_by_format_readers():
    fixtures = make_negative_assets()

    with pytest.raises((OSError, UnidentifiedImageError)):
        with Image.open(BytesIO(fixtures["truncated_png"].content)) as image:
            image.verify()

    mismatch = fixtures["mime_mismatch"]
    with Image.open(BytesIO(mismatch.content)) as image:
        assert image.format == "PNG"
    assert mismatch.filename.endswith(".pdf")
    assert mismatch.media_type == "application/pdf"

    with pytest.raises((PdfReadError, OSError)):
        PdfReader(BytesIO(fixtures["truncated_pdf"].content))

    assert fixtures["unsupported_binary"].filename.endswith(".exe")
