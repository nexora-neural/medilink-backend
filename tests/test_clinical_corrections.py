"""ML-72 route-contract and validation tests without PostgreSQL."""

import json
from pathlib import Path
from unittest import TestCase
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.database.session import get_session
from app.main import app
from app.modules.clinical_records import service
from app.modules.clinical_records.schemas import (
    ClinicalVersionInput,
    CorrectionDecision,
    ReasonInput,
)
from app.modules.identity.auth import get_current_user
from app.modules.identity.models import User
from app.modules.identity.request_limits import require_authenticated_rate_limit

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]


def contract_schema_shape(schema, document):
    if isinstance(schema, list):
        return [contract_schema_shape(item, document) for item in schema]
    if not isinstance(schema, dict):
        return schema
    if "$ref" in schema:
        ref = schema["$ref"].rsplit("/", maxsplit=1)[1]
        return contract_schema_shape(document["components"]["schemas"][ref], document)
    if "anyOf" in schema and len(schema["anyOf"]) == 2:
        non_null = [item for item in schema["anyOf"] if item.get("type") != "null"]
        if len(non_null) == 1:
            return contract_schema_shape(non_null[0], document)
    return {
        key: contract_schema_shape(value, document)
        for key, value in schema.items()
        if key != "title"
    }


class ClinicalCorrectionContractTests(TestCase):
    def setUp(self):
        self.patient_id = uuid4()
        self.actor = User(id=self.patient_id, firebase_uid="synthetic", status="active")

        async def session():
            yield object()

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
        self.client = TestClient(app, raise_server_exceptions=False)

    def test_routes_match_ml72_contract(self):
        schema = app.openapi()
        operations = {
            ("/api/v1/clinical-records/{record_id}/versions", "post"): "medilink_029",
            ("/api/v1/clinical-records/{record_id}/history", "get"): "medilink_030",
            (
                "/api/v1/clinical-records/{record_id}/correction-requests",
                "post",
            ): "medilink_038",
            (
                "/api/v1/clinical-records/{record_id}/correction-requests",
                "get",
            ): "medilink_039",
            ("/api/v1/correction-requests/{correction_id}/decision", "post"): "medilink_040",
        }
        for (path, method), operation_id in operations.items():
            with self.subTest(path=path, method=method):
                operation = schema["paths"][path][method]
                self.assertEqual(operation["operationId"], operation_id)
                self.assertIn("201" if method == "post" else "200", operation["responses"])
                self.assertIn("503", operation["responses"])
                if method == "post":
                    self.assertIn("409", operation["responses"])
        for path in (
            "/api/v1/clinical-records/{record_id}/versions",
            "/api/v1/clinical-records/{record_id}/correction-requests",
            "/api/v1/correction-requests/{correction_id}/decision",
        ):
            header = next(
                parameter
                for parameter in schema["paths"][path]["post"]["parameters"]
                if parameter["name"] == "Idempotency-Key"
            )
            self.assertTrue(header["required"])
            self.assertEqual(header["schema"]["minLength"], 8)

    def test_reference_openapi_matches_runtime_operations(self):
        runtime = app.openapi()
        contract = json.loads(
            (REPOSITORY_ROOT / "docs/reference-contract/03_OPENAPI.json").read_text()
        )
        paths = (
            "/api/v1/clinical-records/{record_id}/versions",
            "/api/v1/clinical-records/{record_id}/history",
            "/api/v1/clinical-records/{record_id}/correction-requests",
            "/api/v1/correction-requests/{correction_id}/decision",
        )
        for path in paths:
            for method, expected in contract["paths"][path].items():
                if method not in {"get", "post"}:
                    continue
                with self.subTest(path=path, method=method):
                    actual = runtime["paths"][path][method]
                    self.assertEqual(actual["operationId"], expected["operationId"])
                    self.assertEqual(set(actual["responses"]), set(expected["responses"]))
                    actual_params = {
                        (item["name"], item["in"], item.get("required", False))
                        for item in actual.get("parameters", [])
                    }
                    expected_params = {
                        (item["name"], item["in"], item.get("required", False))
                        for item in expected.get("parameters", [])
                    }
                    self.assertEqual(actual_params, expected_params)
                    if "requestBody" in expected:
                        actual_body = actual["requestBody"]
                        expected_body = expected["requestBody"]
                        self.assertEqual(actual_body["required"], expected_body["required"])
                        for media_type, expected_content in expected_body["content"].items():
                            self.assertEqual(
                                contract_schema_shape(
                                    actual_body["content"][media_type]["schema"], runtime
                                ),
                                contract_schema_shape(expected_content["schema"], contract),
                            )

    def test_invalid_version_and_decision_payloads_are_rejected(self):
        base = {
            "type": "condition",
            "title": "Synthetic condition",
            "recorded_at": "2026-11-23T10:00:00Z",
            "reason": "Correct synthetic typo",
        }
        for changes in (
            {"reason": "  "},
            {"type": "prescription"},
            {"source": "doctor"},
            {"reason": "r" * 1001},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValidationError):
                ClinicalVersionInput.model_validate(base | changes)
        for payload in (
            {"request_status": "open", "reason": "still open"},
            {"request_status": "accepted", "reason": "  "},
            {"request_status": "accepted", "reason": "ok", "source": "doctor"},
        ):
            with self.subTest(payload=payload), self.assertRaises(ValidationError):
                CorrectionDecision.model_validate(payload)
        with self.assertRaises(ValidationError):
            ReasonInput.model_validate({"reason": "\t"})

    def test_missing_idempotency_key_is_a_safe_validation_error(self):
        record_id = uuid4()
        body = {
            "type": "condition",
            "title": "Synthetic condition",
            "recorded_at": "2026-11-23T10:00:00Z",
            "reason": "Correct synthetic typo",
        }
        with patch.object(service, "create_version", new_callable=AsyncMock) as create:
            response = self.client.post(f"/api/v1/clinical-records/{record_id}/versions", json=body)
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json()["code"], "VALIDATION_ERROR")
        self.assertNotIn("Correct synthetic typo", response.text)
        create.assert_not_awaited()

    def test_invalid_request_body_and_unknown_query_fields_are_safe(self):
        record_id = uuid4()
        response = self.client.post(
            f"/api/v1/clinical-records/{record_id}/correction-requests",
            content="{bad",
            headers={"Content-Type": "application/json", "Idempotency-Key": "ml72-test-001"},
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["code"], "BAD_REQUEST")
        for path in (
            f"/api/v1/clinical-records/{record_id}/history",
            f"/api/v1/clinical-records/{record_id}/correction-requests",
        ):
            query = self.client.get(path + "?page=1&private=value")
            self.assertEqual(query.status_code, 422)
            self.assertEqual(query.json()["code"], "VALIDATION_ERROR")
        invalid_page = self.client.get(f"/api/v1/clinical-records/{record_id}/history?page=0")
        self.assertEqual(invalid_page.status_code, 422)
        self.assertEqual(invalid_page.json()["code"], "VALIDATION_ERROR")
