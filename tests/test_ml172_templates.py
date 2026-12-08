"""ML-172 shortcut ownership, state and prescription safety regressions."""

import json
from contextlib import ExitStack
from pathlib import Path
from unittest import TestCase, skipUnless
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError

from app.modules.audit.models import AuditEvent
from app.modules.prescriptions import template_repository, template_service
from app.modules.prescriptions.core_models import Prescription
from app.modules.prescriptions.template_history_models import PrescriptionTemplateHistory
from tests import test_ml154_lifecycle_contract as contract
from tests.ml154_fixtures import URL, LifecycleFixture

ROOT = "/api/v1/me/prescription-templates"
ITEM = {
    "medicine_name_snapshot": "Synthetic medicine",
    "strength": "500 mg",
    "dose_text": "One",
    "frequency": "daily",
    "is_prn": False,
}


class TemplateContractTests(TestCase):
    def setUp(self):
        contract.LifecycleContractTests.setUp(self)

    def test_invalid_inputs_rejected_before_writes(self):
        for body in [
            {"name": " ", "template_type": "template", "items": [ITEM]},
            {"name": "Good", "template_type": "template", "items": []},
            {
                "name": "Good",
                "template_type": "template",
                "items": [ITEM],
                "patient_id": str(uuid4()),
            },
        ]:
            self.assertEqual(self.client.post(ROOT, json=body).status_code, 422)

        path = f"/api/v1/prescription-templates/{uuid4()}"

        for body in [{}, {"items": None}, {"name": " "}, {"status": "active"}]:
            self.assertEqual(self.client.patch(path, json=body).status_code, 422)

        self.assertEqual(
            self.client.post(path + "/archive", json={"reason": " "}).status_code,
            422,
        )

    def test_template_inputs_keep_legacy_reminder_field_out_of_responses(self):
        from app.modules.prescriptions.template_schemas import (
            TemplateInput,
            TemplateItemRead,
            TemplatePatch,
        )

        for reminders in ([], ["08:00"]):
            with self.subTest(reminders=reminders):
                item = {**ITEM, "suggested_reminder_times": reminders}
                TemplateInput.model_validate(
                    {"name": "Compatible", "template_type": "template", "items": [item]}
                )
                TemplatePatch.model_validate({"items": [item]})

        self.assertNotIn("suggested_reminder_times", TemplateItemRead.model_fields)

    def test_malformed_json_returns_400_without_calling_services(self):
        path = f"/api/v1/prescription-templates/{uuid4()}"

        with ExitStack() as stack:
            writes = [
                stack.enter_context(patch.object(template_service, name, new_callable=AsyncMock))
                for name in ("create_template", "edit_template", "archive_template")
            ]

            for method, url in [
                ("POST", ROOT),
                ("PATCH", path),
                ("POST", path + "/archive"),
            ]:
                for body in ("{", '{"name":"PRIVATE_SYNTHETIC_VALUE",}'):
                    with self.subTest(method=method, url=url, body=body):
                        result = self.client.request(
                            method,
                            url,
                            content=body,
                            headers={"Content-Type": "application/json"},
                        )

                        self.assertEqual(result.status_code, 400, result.text)
                        self.assertEqual(result.json()["code"], "INVALID_REQUEST")
                        self.assertEqual(
                            result.json()["field_errors"],
                            {"request": ["Invalid JSON body."]},
                        )
                        self.assertEqual(
                            result.json()["request_id"],
                            result.headers["X-Request-ID"],
                        )
                        self.assertEqual(result.headers["Cache-Control"], "no-store")
                        self.assertNotIn("PRIVATE_SYNTHETIC_VALUE", result.text)

            for write in writes:
                write.assert_not_awaited()

    def test_openapi_documents_full_contract_response_set(self):
        spec = self.client.get("/openapi.json").json()
        template_item_schemas = spec["components"]["schemas"]
        input_schema = template_item_schemas["PrescriptionItemInput"]
        output_schema = template_item_schemas["TemplateItemRead"]
        self.assertIn("suggested_reminder_times", input_schema["properties"])
        self.assertIn("strength", input_schema["properties"])
        self.assertNotIn("suggested_reminder_times", output_schema["properties"])
        self.assertIn("strength", output_schema["properties"])
        create_items = template_item_schemas["TemplateInput"]["properties"]["items"]
        self.assertEqual(
            create_items["items"]["$ref"], "#/components/schemas/PrescriptionItemInput"
        )
        patch_items = template_item_schemas["TemplatePatch"]["properties"]["items"]
        self.assertEqual(
            patch_items["anyOf"][0]["items"]["$ref"],
            "#/components/schemas/PrescriptionItemInput",
        )
        response_item = template_item_schemas["TemplateRead"]["properties"]["items"]["items"]
        self.assertEqual(response_item["$ref"], "#/components/schemas/TemplateItemRead")

        reference = json.loads(
            (Path(__file__).parents[1] / "docs/reference-contract/03_OPENAPI.json").read_text()
        )
        reference_schemas = reference["components"]["schemas"]
        self.assertIn(
            "suggested_reminder_times",
            reference_schemas["PrescriptionItemInput"]["properties"],
        )
        self.assertIn("strength", reference_schemas["PrescriptionItemInput"]["properties"])
        self.assertNotIn(
            "suggested_reminder_times",
            reference_schemas["PrescriptionTemplateItemRead"]["properties"],
        )
        self.assertIn(
            "strength", reference_schemas["PrescriptionTemplateItemRead"]["properties"]
        )
        for schema_name in ("PrescriptionTemplateInput", "PrescriptionTemplatePatch"):
            with self.subTest(reference_schema=schema_name):
                item_schema = reference_schemas[schema_name]["properties"]["items"]["items"]
                self.assertEqual(
                    item_schema["$ref"],
                    "#/components/schemas/PrescriptionItemInput",
                )
        response_items = reference_schemas["PrescriptionTemplateRead"]["properties"]["items"][
            "items"
        ]
        self.assertEqual(
            response_items["$ref"],
            "#/components/schemas/PrescriptionTemplateItemRead",
        )

        error_codes = {
            "400",
            "401",
            "403",
            "404",
            "409",
            "422",
            "429",
            "500",
        }

        operations = [
            ("get", ROOT, "200"),
            ("post", ROOT, "201"),
            (
                "patch",
                "/api/v1/prescription-templates/{template_id}",
                "200",
            ),
            (
                "post",
                "/api/v1/prescription-templates/{template_id}/archive",
                "201",
            ),
        ]

        for method, path, success_code in operations:
            with self.subTest(method=method, path=path):
                operation = spec["paths"][path][method]
                responses = operation["responses"]

                self.assertEqual(
                    set(responses),
                    error_codes | {success_code},
                )
                self.assertTrue(operation.get("security"))

                for code in error_codes:
                    with self.subTest(status=code):
                        schema = responses[code]["content"]["application/json"]["schema"]

                        self.assertEqual(
                            schema["$ref"],
                            "#/components/schemas/ClinicalWriteErrorResponse",
                        )


@skipUnless(URL, "Set ML154_TEST_DATABASE_URL to a migrated disposable test database")
class TemplatePostgresTests(LifecycleFixture):
    async def test_owned_crud_archive_and_no_prescriptions_created(self):
        self.actor = self.doctor
        before = await self.db.scalar(select(func.count()).select_from(Prescription))

        body = {
            "name": " Example ",
            "template_type": "favourite",
            "items": [{**ITEM, "suggested_reminder_times": []}],
        }
        result = await self.client.post(ROOT, json=body)

        self.assertEqual(result.status_code, 201, result.text)
        row = result.json()["template"]
        self.assertEqual(row["name"], "Example")
        self.assertEqual(row["doctor_user_id"], str(self.doctor.id))
        self.assertEqual(row["items"][0]["strength"], "500 mg")
        self.assertNotIn("suggested_reminder_times", row["items"][0])

        path = f"/api/v1/prescription-templates/{row['id']}"

        duplicate = await self.client.post(ROOT, json={**body, "name": "example"})
        self.assertEqual(duplicate.status_code, 409, duplicate.text)

        listing = await self.client.get(ROOT + "?template_type=favourite&status=active")
        self.assertEqual(listing.json()["total"], 1)

        changed = await self.client.patch(
            path,
            json={
                "name": "Updated",
                "items": [
                    {
                        **ITEM,
                        "strength": "250 mg",
                        "dose_text": "Two",
                        "suggested_reminder_times": ["08:00"],
                    }
                ],
            },
        )
        self.assertEqual(changed.status_code, 200, changed.text)
        self.assertEqual(
            changed.json()["template"]["items"][0]["dose_text"],
            "Two",
        )
        self.assertEqual(changed.json()["template"]["items"][0]["strength"], "250 mg")

        self.actor = self.patient
        self.assertEqual((await self.client.get(ROOT)).status_code, 403)

        self.actor = self.doctor
        archived = await self.client.post(
            path + "/archive",
            json={"reason": "No longer needed"},
        )
        self.assertEqual(archived.status_code, 201, archived.text)
        self.assertEqual(archived.json()["template"]["status"], "archived")

        history = (
            await self.db.scalars(
                select(PrescriptionTemplateHistory).where(
                    PrescriptionTemplateHistory.template_id == UUID(row["id"])
                )
            )
        ).all()

        by_action = {entry.action: entry for entry in history}
        self.assertEqual(len(history), 3)

        created, updated, archive = [
            by_action[action] for action in ("created", "updated", "archived")
        ]

        self.assertEqual(
            created.after_snapshot["items"][0]["dose_text"],
            "One",
        )
        self.assertEqual(updated.before_snapshot, created.after_snapshot)
        self.assertEqual(
            updated.after_snapshot["items"][0]["dose_text"],
            "Two",
        )
        self.assertEqual(created.after_snapshot["items"][0]["strength"], "500 mg")
        self.assertEqual(updated.after_snapshot["items"][0]["strength"], "250 mg")
        self.assertEqual(archive.before_snapshot, updated.after_snapshot)
        self.assertEqual(archive.after_snapshot["status"], "archived")
        self.assertEqual(archive.reason, "No longer needed")
        self.assertTrue(all(entry.actor_user_id == self.doctor.id for entry in history))

        for statement in [
            "UPDATE prescription_template_history SET reason = 'tampered'",
            "DELETE FROM prescription_template_history",
            "TRUNCATE prescription_template_history",
        ]:
            with self.assertRaises(DBAPIError):
                async with self.db.begin_nested():
                    await self.db.execute(text(statement))

        self.assertEqual(
            (await self.client.patch(path, json={"name": "Again"})).status_code,
            409,
        )
        self.assertEqual(
            (await self.client.get(ROOT + "?status=archived")).json()["total"],
            1,
        )
        self.assertEqual(
            await self.db.scalar(select(func.count()).select_from(Prescription)),
            before,
        )

        events = (
            await self.db.scalars(
                select(AuditEvent.action).where(
                    AuditEvent.target_type == "prescription_templates",
                    AuditEvent.target_id == UUID(row["id"]),
                )
            )
        ).all()

        self.assertEqual(
            set(events),
            {
                "prescription_template.created",
                "prescription_template.updated",
                "prescription_template.archived",
            },
        )

    async def test_another_verified_doctor_cannot_edit(self):
        from tests.test_ml155_schedules_postgres import SchedulePostgresTests

        self.actor = self.doctor
        result = await self.client.post(
            ROOT,
            json={
                "name": "Private",
                "template_type": "template",
                "items": [ITEM],
            },
        )
        self.assertEqual(result.status_code, 201, result.text)
        template_id = result.json()["template"]["id"]

        self.actor = await SchedulePostgresTests.user(self, "doctor")
        await self.db.commit()

        self.assertEqual((await self.client.get(ROOT)).json()["total"], 0)

        self.assertEqual(
            (
                await self.client.patch(
                    f"/api/v1/prescription-templates/{template_id}",
                    json={"name": "Stolen"},
                )
            ).status_code,
            404,
        )
        self.assertEqual(
            (
                await self.client.post(
                    f"/api/v1/prescription-templates/{template_id}/archive",
                    json={"reason": "No"},
                )
            ).status_code,
            404,
        )

    async def test_history_failure_rolls_back_items_and_audit(self):
        self.actor = self.doctor
        created = await self.client.post(
            ROOT,
            json={
                "name": "Atomic",
                "template_type": "template",
                "items": [ITEM],
            },
        )
        self.assertEqual(created.status_code, 201, created.text)
        template_id = created.json()["template"]["id"]

        original_append = template_repository.append_history

        async def fail_after_history(*args, **kwargs):
            await original_append(*args, **kwargs)
            raise RuntimeError("Synthetic history failure")

        with patch.object(
            template_repository,
            "append_history",
            fail_after_history,
        ):
            result = await self.client.patch(
                f"/api/v1/prescription-templates/{template_id}",
                json={
                    "name": "Should roll back",
                    "items": [{**ITEM, "dose_text": "Changed"}],
                },
            )

        self.assertEqual(result.status_code, 500, result.text)

        listing = await self.client.get(ROOT)
        row = listing.json()["items"][0]

        self.assertEqual(row["name"], "Atomic")
        self.assertEqual(row["items"][0]["dose_text"], "One")

        count = await self.db.scalar(
            select(func.count())
            .select_from(PrescriptionTemplateHistory)
            .where(PrescriptionTemplateHistory.template_id == UUID(template_id))
        )
        self.assertEqual(count, 1)

        events = (
            await self.db.scalars(
                select(AuditEvent.action).where(AuditEvent.target_id == UUID(template_id))
            )
        ).all()
        self.assertEqual(events, ["prescription_template.created"])
