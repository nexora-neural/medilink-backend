"""Contract and validation checks for dose responses."""

from datetime import UTC, datetime
from unittest import TestCase

from pydantic import ValidationError

from app.main import app
from app.modules.medication.schemas import DoseCorrectionInput, DoseResponseInput


class DoseResponseContractTests(TestCase):
    def test_routes_and_required_idempotency(self):
        paths = app.openapi()["paths"]
        for path, method, operation in [
            ("/api/v1/dose-occurrences/{occurrence_id}/responses", "post", "medilink_074"),
            ("/api/v1/dose-occurrences/{occurrence_id}/responses", "get", "medilink_076"),
            ("/api/v1/medication-logs/{log_id}/corrections", "post", "medilink_075"),
        ]:
            route = paths[path][method]
            self.assertEqual(route["operationId"], operation)
            if method == "post":
                self.assertTrue(
                    any(
                        p["name"] == "Idempotency-Key" and p["required"]
                        for p in route["parameters"]
                    )
                )

    def test_response_validation(self):
        now = datetime.now(UTC)
        DoseResponseInput(response="taken", reported_taken_at=now)
        DoseResponseInput(response="skipped")
        for data in [
            dict(response="taken"),
            dict(response="skipped", reported_taken_at=now),
            dict(response="other"),
            dict(response="taken", reported_taken_at="2026-01-01T12:00:00"),
        ]:
            with self.assertRaises(ValidationError):
                DoseResponseInput(**data)
        with self.assertRaises(ValidationError):
            DoseCorrectionInput(response="skipped", correction_reason="   ")
