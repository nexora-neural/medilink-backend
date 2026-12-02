"""PR95 requested-change regressions: runtime validation and published contract."""

import json
from pathlib import Path
from unittest import TestCase
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.database.session import get_session
from app.main import app
from app.modules.identity.auth import get_current_user
from app.modules.identity.request_limits import (
    require_authenticated_rate_limit,
    require_resolution_rate_limit,
)
from app.modules.prescriptions import sharing

ROOT = "/api/v1/prescription-shares"


class ReviewContractTests(TestCase):
    def setUp(self):
        self.overrides = patch.dict(
            app.dependency_overrides,
            {
                get_current_user: lambda: object(),
                get_session: lambda: None,
                require_authenticated_rate_limit: lambda: None,
                require_resolution_rate_limit: lambda: None,
            },
        )
        self.overrides.start()
        self.addCleanup(self.overrides.stop)
        audit = patch("app.main.record_api_request", new=AsyncMock())
        audit.start()
        self.addCleanup(audit.stop)
        self.client = TestClient(app)
        self.sid = str(uuid4())

    def test_unknown_query_rejected_before_every_service(self):
        cases = [
            ("POST", ROOT, "create", {"prescription_id": self.sid}),
            ("GET", "/api/v1/me/prescription-shares", "listing", None),
            (
                "POST",
                ROOT + "/claim",
                "claim",
                {"claim_token": "synthetic", "organization_id": self.sid},
            ),
            ("GET", ROOT + "/" + self.sid, "operate", None),
            ("POST", ROOT + "/" + self.sid + "/confirm", "operate", None),
            ("POST", ROOT + "/" + self.sid + "/revoke", "operate", {"reason": "Synthetic"}),
            ("GET", ROOT + "/" + self.sid + "/prescription", "operate", None),
        ]
        for method, path, name, body in cases:
            with (
                self.subTest(path=path),
                patch.object(sharing, name, new_callable=AsyncMock) as service,
            ):
                response = self.client.request(
                    method, path + "?unknown=1", **({"json": body} if body else {})
                )
                self.assertEqual(response.status_code, 422, response.text)
                self.assertEqual(response.json()["code"], "VALIDATION_ERROR")
                self.assertIn("request_id", response.json())
                service.assert_not_awaited()

    def test_confirm_rejects_any_supplied_body_with_400(self):
        with patch.object(sharing, "operate", new_callable=AsyncMock) as service:
            for body in ["{}", "null", '{"confirm":true}', " ", "{"]:
                with self.subTest(body=body):
                    response = self.client.post(ROOT + "/" + self.sid + "/confirm", content=body)
                    self.assertEqual(response.status_code, 400, response.text)
                    self.assertIn("request_id", response.json())
            service.assert_not_awaited()

    def test_empty_confirm_and_known_pagination_reach_service(self):
        for method, path, name in [
            ("POST", ROOT + "/" + self.sid + "/confirm", "operate"),
            ("GET", "/api/v1/me/prescription-shares?page=2&page_size=10", "listing"),
        ]:
            with patch.object(
                sharing, name, new=AsyncMock(side_effect=HTTPException(409))
            ) as service:
                self.assertEqual(self.client.request(method, path).status_code, 409)
                service.assert_awaited_once()

    def test_all_seven_openapi_operations_match_ids_errors_and_reason(self):
        canonical = json.loads(
            (Path(__file__).parents[1] / "docs/reference-contract/03_OPENAPI.json").read_text()
        )
        spec = self.client.get("/openapi.json").json()
        count = 0
        for path, methods in canonical["paths"].items():
            if "prescription-shares" not in path:
                continue
            for method, expected in methods.items():
                actual = spec["paths"][path][method]
                self.assertEqual(actual["operationId"], expected["operationId"])
                self.assertTrue(actual["security"])
                for code in ["400", "401", "403", "404", "409", "422", "429", "500"]:
                    ref = actual["responses"][code]["content"]["application/json"]["schema"]["$ref"]
                    model = spec["components"]["schemas"][ref.rsplit("/", 1)[1]]
                    self.assertEqual(
                        set(model["required"]), {"code", "message", "field_errors", "request_id"}
                    )
                count += 1
        self.assertEqual(count, 7)
        revoke = spec["paths"][ROOT + "/{share_id}/revoke"]["post"]["requestBody"]
        reason_ref = revoke["content"]["application/json"]["schema"]["$ref"]
        self.assertTrue(reason_ref.endswith("ReasonInput"))
        reason = spec["components"]["schemas"][reason_ref.rsplit("/", 1)[1]]
        self.assertEqual(reason["additionalProperties"], False)
        self.assertEqual(reason["properties"]["reason"]["minLength"], 1)
        self.assertEqual(reason["properties"]["reason"]["maxLength"], 1000)
