"""ML-153 input/output schema and OpenAPI contract checks."""

import json
from pathlib import Path
from unittest import TestCase

from pydantic import ValidationError

from app.main import app
from app.modules.prescriptions.schemas import (
    PrescriptionReviewInput,
    PrescriptionReviewsRead,
)


class PrescriptionReviewContractTests(TestCase):
    def test_input_accepts_contract_outcomes_and_optional_notes(self):
        for outcome in ("reviewed", "approved", "needs_clarification", "not_accepted"):
            with self.subTest(outcome=outcome):
                payload = PrescriptionReviewInput.model_validate(
                    {"outcome": outcome, "notes": "Synthetic review note"}
                )
                self.assertEqual(payload.outcome, outcome)
                self.assertEqual(payload.notes, "Synthetic review note")

        self.assertIsNone(PrescriptionReviewInput(outcome="reviewed").notes)

    def test_input_rejects_unknown_outcome_extra_fields_and_long_notes(self):
        for data in (
            {"outcome": "unknown"},
            {"outcome": "reviewed", "extra": "not accepted"},
            {"outcome": "reviewed", "notes": "x" * 2001},
            {"outcome": "reviewed", "notes": None},
        ):
            with self.subTest(data=list(data)):
                with self.assertRaises(ValidationError):
                    PrescriptionReviewInput.model_validate(data)

    def test_response_matches_declared_review_event_fields(self):
        schema = PrescriptionReviewsRead.model_json_schema()
        self.assertEqual(
            set(schema["properties"]),
            {"id", "prescription_id", "reviewer_user_id", "outcome", "notes", "reviewed_at"},
        )
        self.assertEqual(
            set(schema["required"]),
            {"id", "prescription_id", "reviewer_user_id", "outcome", "reviewed_at"},
        )
        self.assertTrue(schema["additionalProperties"] is False)

    def test_route_and_approved_openapi_define_the_same_idempotent_action(self):
        openapi_path = Path(__file__).parents[1] / "docs/reference-contract/03_OPENAPI.json"
        approved = json.loads(openapi_path.read_text())
        path = "/api/v1/prescriptions/{prescription_id}/reviews"
        operation = approved["paths"][path]["post"]
        self.assertEqual(operation["operationId"], "medilink_050")
        self.assertEqual(
            {response for response in operation["responses"]},
            {"201", "400", "401", "403", "404", "409", "422", "429", "500", "503"},
        )
        approved_key = next(
            parameter
            for parameter in operation["parameters"]
            if parameter["name"] == "Idempotency-Key"
        )
        self.assertEqual(approved_key["in"], "header")
        self.assertTrue(approved_key["required"])
        self.assertEqual(approved_key["schema"]["minLength"], 8)
        self.assertEqual(approved_key["schema"]["maxLength"], 128)

        runtime = app.openapi()["paths"][path]["post"]
        self.assertEqual(runtime["operationId"], operation["operationId"])
        self.assertEqual(runtime["responses"]["201"]["content"]["application/json"]["schema"]["$ref"],
                         "#/components/schemas/PrescriptionReviewsRead")
        self.assertIn("503", runtime["responses"])
        runtime_key = next(
            parameter
            for parameter in runtime["parameters"]
            if parameter["name"] == "Idempotency-Key"
        )
        self.assertEqual(runtime_key["in"], "header")
        self.assertTrue(runtime_key["required"])
        self.assertEqual(runtime_key["schema"]["minLength"], 8)
        self.assertEqual(runtime_key["schema"]["maxLength"], 128)
        self.assertIn("IDEMPOTENCY_CONFLICT", operation["responses"]["409"]["description"])
        input_schema = app.openapi()["components"]["schemas"]["PrescriptionReviewInput"]
        approved_input = approved["components"]["schemas"]["PrescriptionReviewInput"]
        self.assertEqual(input_schema["required"], approved_input["required"])
        self.assertEqual(
            input_schema["additionalProperties"],
            approved_input["additionalProperties"],
        )
        self.assertEqual(
            input_schema["properties"]["outcome"]["enum"],
            approved_input["properties"]["outcome"]["enum"],
        )
        self.assertEqual(input_schema["properties"]["notes"]["type"], "string")
        self.assertEqual(input_schema["properties"]["notes"]["maxLength"], 2000)
