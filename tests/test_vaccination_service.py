from datetime import UTC, date, datetime
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from fastapi import HTTPException

from app.modules.vaccinations import service
from app.modules.vaccinations.schemas import VaccinationInput, VaccinationVersionInput


class VaccinationServiceTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.patient = uuid4()
        self.doctor = uuid4()
        self.consultation = uuid4()
        self.record_id = uuid4()
        self.request_id = "vaccination-test-request"

        self.patient_actor = {
            "id": self.patient,
            "is_patient": True,
            "is_doctor": False,
            "is_verified_doctor": False,
        }

        self.doctor_actor = {
            "id": self.doctor,
            "is_patient": False,
            "is_doctor": True,
            "is_verified_doctor": True,
        }

        self.original = SimpleNamespace(
            id=self.record_id,
            patient_user_id=self.patient,
            recorded_by=self.patient,
            source="patient",
            status="active",
            organization_id=None,
            consultation_id=self.consultation,
        )

        self.response_row = {
            "id": uuid4(),
            "patient_user_id": self.patient,
            "vaccine_name": "Tetanus",
            "administered_on": date(2026, 1, 10),
            "dose_details": "Dose 1",
            "next_dose_on": None,
            "recorded_by": self.patient,
            "source": "patient",
            "organization_id": None,
            "notes": "Corrected entry",
            "created_at": datetime.now(UTC),
            "supersedes_id": self.record_id,
            "correction_reason": "Incorrect date",
        }

    def version_body(self):
        return VaccinationVersionInput(
            consultation_id=self.consultation,
            vaccine_name="Tetanus",
            administered_on=date(2026, 1, 10),
            dose_details="Dose 1",
            notes="Corrected entry",
            reason="Incorrect date",
        )

    async def test_patient_correction_preserves_original_consultation(self):
        insert = AsyncMock(return_value=self.response_row)
        mark = AsyncMock()
        audit = AsyncMock()
        replay = AsyncMock(return_value=None)
        save = AsyncMock()

        with (
            patch.object(
                service.repository, "lock_vaccination", AsyncMock(return_value=self.original)
            ),
            patch.object(
                service.repository, "fetch_one", AsyncMock(return_value={"status": "active"})
            ),
            patch.object(service.repository, "insert_vaccination", insert),
            patch.object(service.repository, "mark_superseded", mark),
            patch.object(service, "append_event", audit),
            patch.object(service, "lock_and_replay", replay),
            patch.object(service, "request_digest", return_value="test-digest"),
            patch.object(service, "save_success", save),
        ):
            result = await service.create_version(
                object(),
                self.patient_actor,
                self.record_id,
                self.version_body(),
                "vaccination-key-001",
                self.request_id,
                {"reason": "Incorrect date"},
            )

        self.assertEqual(result.id, self.response_row["id"])
        inserted_body = insert.await_args.args[1]
        self.assertEqual(inserted_body.consultation_id, self.consultation)
        self.assertEqual(insert.await_args.kwargs["previous"], self.record_id)
        self.assertEqual(insert.await_args.kwargs["reason"], "Incorrect date")
        mark.assert_awaited_once()
        audit.assert_awaited_once()
        save.assert_awaited_once()

    async def test_patient_cannot_correct_another_authors_record(self):
        self.original.recorded_by = self.doctor

        with (
            patch.object(
                service.repository, "lock_vaccination", AsyncMock(return_value=self.original)
            ),
            patch.object(
                service.repository, "fetch_one", AsyncMock(return_value={"status": "active"})
            ),
        ):
            with self.assertRaises(HTTPException) as raised:
                await service.create_version(
                    object(),
                    self.patient_actor,
                    self.record_id,
                    self.version_body(),
                    "vaccination-key-002",
                    self.request_id,
                    {"reason": "Incorrect date"},
                )

        self.assertEqual(raised.exception.status_code, 403)

    async def test_patient_cannot_create_vaccination_record(self):
        body = VaccinationInput(
            consultation_id=self.consultation,
            vaccine_name="Tetanus",
            administered_on=date(2026, 1, 10),
        )

        with (
            patch.object(
                service.repository, "fetch_one", AsyncMock(return_value={"status": "active"})
            ),
            patch.object(service.repository, "insert_vaccination", AsyncMock()) as insert,
        ):
            with self.assertRaises(HTTPException) as raised:
                await service.create_vaccination(
                    object(),
                    self.patient_actor,
                    self.patient,
                    body,
                    self.request_id,
                )

        self.assertEqual(raised.exception.status_code, 403)
        insert.assert_not_awaited()

    async def test_version_idempotency_replay_does_not_insert_again(self):
        insert = AsyncMock()
        replay = AsyncMock(return_value={"response_body": self.response_row})
        save = AsyncMock()

        with (
            patch.object(
                service.repository, "lock_vaccination", AsyncMock(return_value=self.original)
            ),
            patch.object(
                service.repository, "fetch_one", AsyncMock(return_value={"status": "active"})
            ),
            patch.object(service.repository, "insert_vaccination", insert),
            patch.object(service, "lock_and_replay", replay),
            patch.object(service, "request_digest", return_value="test-digest"),
            patch.object(service, "save_success", save),
        ):
            result = await service.create_version(
                object(),
                self.patient_actor,
                self.record_id,
                self.version_body(),
                "vaccination-key-replay",
                self.request_id,
                {"reason": "Incorrect date"},
            )

        self.assertEqual(result.id, self.response_row["id"])
        insert.assert_not_awaited()
        save.assert_not_awaited()

    async def test_superseded_record_returns_stale_version_conflict(self):
        self.original.status = "superseded"

        with (
            patch.object(
                service.repository, "lock_vaccination", AsyncMock(return_value=self.original)
            ),
            patch.object(
                service.repository, "fetch_one", AsyncMock(return_value={"status": "active"})
            ),
            patch.object(service, "lock_and_replay", AsyncMock(return_value=None)),
            patch.object(service, "request_digest", return_value="test-digest"),
            patch.object(service.repository, "insert_vaccination", AsyncMock()) as insert,
        ):
            with self.assertRaises(service.VaccinationConflict) as raised:
                await service.create_version(
                    object(),
                    self.patient_actor,
                    self.record_id,
                    self.version_body(),
                    "vaccination-key-stale",
                    self.request_id,
                    {"reason": "Incorrect date"},
                )

        self.assertEqual(raised.exception.status_code, 409)
        self.assertEqual(raised.exception.error_code, "STALE_VERSION")
        insert.assert_not_awaited()

    async def test_unverified_doctor_cannot_create_vaccination(self):
        unverified = {
            **self.doctor_actor,
            "is_verified_doctor": False,
        }
        body = VaccinationInput(
            consultation_id=self.consultation,
            vaccine_name="Tetanus",
            administered_on=date(2026, 1, 10),
        )

        with (
            patch.object(
                service.repository, "fetch_one", AsyncMock(return_value={"status": "active"})
            ),
            patch.object(service.repository, "insert_vaccination", AsyncMock()) as insert,
        ):
            with self.assertRaises(HTTPException) as raised:
                await service.create_vaccination(
                    object(),
                    unverified,
                    self.patient,
                    body,
                    self.request_id,
                )

        self.assertEqual(raised.exception.status_code, 403)
        insert.assert_not_awaited()

    async def test_doctor_without_current_grant_cannot_create_vaccination(self):
        body = VaccinationInput(
            consultation_id=self.consultation,
            vaccine_name="Tetanus",
            administered_on=date(2026, 1, 10),
        )

        with (
            patch.object(
                service.repository, "fetch_one", AsyncMock(return_value={"status": "active"})
            ),
            patch.object(service.repository, "insert_vaccination", AsyncMock()) as insert,
            patch.object(service, "_grant", AsyncMock(return_value=None)),
        ):
            with self.assertRaises(HTTPException) as raised:
                await service.create_vaccination(
                    object(),
                    self.doctor_actor,
                    self.patient,
                    body,
                    self.request_id,
                )

        self.assertEqual(raised.exception.status_code, 404)
        insert.assert_not_awaited()

    async def test_history_endpoint_is_registered_with_pagination(self):
        from app.modules.vaccinations.router import router

        route = next(
            route
            for route in router.routes
            if getattr(route, "operation_id", None) == "medilink_036"
        )

        self.assertEqual(route.path, "/vaccinations/{record_id}/history")
        self.assertIn("GET", route.methods)
        parameters = {parameter.name: parameter for parameter in route.dependant.query_params}
        self.assertIn("page", parameters)
        self.assertIn("page_size", parameters)
        self.assertEqual(parameters["page"].field_info.metadata[0].ge, 1)
        self.assertEqual(parameters["page_size"].field_info.metadata[0].ge, 1)
        self.assertEqual(parameters["page_size"].field_info.metadata[1].le, 100)

    async def test_version_endpoint_requires_idempotency_key(self):
        from app.modules.vaccinations.router import router

        route = next(
            route
            for route in router.routes
            if getattr(route, "operation_id", None) == "medilink_035"
        )

        headers = {parameter.alias: parameter for parameter in route.dependant.header_params}
        self.assertIn("Idempotency-Key", headers)
        self.assertTrue(
            headers["Idempotency-Key"].default is __import__("pydantic").fields.PydanticUndefined
        )
        self.assertEqual(headers["Idempotency-Key"].field_info.metadata[0].min_length, 8)
        self.assertEqual(headers["Idempotency-Key"].field_info.metadata[1].max_length, 128)
