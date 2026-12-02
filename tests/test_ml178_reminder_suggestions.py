"""ML-178 contract checks for clinician-authored, non-clinical reminder suggestions."""

import os
import unittest
from datetime import UTC, date, datetime, time, timedelta
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, skipUnless
from unittest.mock import patch
from uuid import uuid4
from zoneinfo import ZoneInfo

from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.database.session import get_session
from app.main import app
from app.modules.identity.auth import AuthenticationError, get_current_user
from app.modules.identity.models import User
from app.modules.identity.request_limits import require_authenticated_rate_limit
from app.modules.medication.frequency import daily_dose_count
from app.modules.prescriptions.core_models import Prescription, PrescriptionItem
from app.modules.prescriptions.repository import create_prescription_items
from app.modules.prescriptions.schemas import (
    PrescriptionInput,
    PrescriptionIssueContent,
    PrescriptionItemInput,
    PrescriptionItemRead,
)
from app.modules.prescriptions.service import validate_reminder_suggestion_author
from app.modules.profiles.models import PatientProfile
from tests import test_ml155_schedules_postgres as ml155


def item_payload(**overrides):
    payload = {
        "medicine_name_snapshot": "Synthetic medicine",
        "dose_text": "1 tablet",
        "route": "oral",
        "frequency": "twice daily",
        "duration_days": 10,
        "instructions": "Synthetic instructions; test data only.",
        "quantity": "20",
        "quantity_unit": "tablet",
        "is_prn": False,
    }
    payload.update(overrides)
    return payload


class FakeSession:
    def __init__(self):
        self.records = []

    def add_all(self, records):
        self.records.extend(records)

    async def flush(self):
        return None

    async def refresh(self, _record):
        return None


class ReminderSuggestionContractTests(unittest.IsolatedAsyncioTestCase):
    def test_old_clients_default_to_no_suggestion(self):
        item = PrescriptionItemInput.model_validate(item_payload())
        self.assertEqual(item.suggested_reminder_times, [])

    def test_suggestions_are_normalized_and_keep_times_only(self):
        item = PrescriptionItemInput.model_validate(
            item_payload(suggested_reminder_times=["20:00", "08:00:00"])
        )
        self.assertEqual(item.suggested_reminder_times, [time(8), time(20)])
        self.assertNotIn("suggested_reminder_times", item_payload())

    def test_rejects_duplicate_suggestions(self):
        with self.assertRaises(ValidationError):
            PrescriptionItemInput.model_validate(
                item_payload(suggested_reminder_times=["08:00", "08:00:00"])
            )

    def test_rejects_suggestion_count_not_matching_daily_frequency(self):
        with self.assertRaises(ValidationError):
            PrescriptionItemInput.model_validate(item_payload(suggested_reminder_times=["08:00"]))

    def test_rejects_suggestions_for_prn_or_unsupported_frequency(self):
        with self.assertRaises(ValidationError):
            PrescriptionItemInput.model_validate(
                item_payload(
                    frequency="twice daily",
                    is_prn=True,
                    suggested_reminder_times=["08:00", "20:00"],
                )
            )
        with self.assertRaises(ValidationError):
            PrescriptionItemInput.model_validate(
                item_payload(frequency="every 8 hours", suggested_reminder_times=["08:00"])
            )

    def test_issue_content_preserves_suggestions_without_changing_clinical_fields(self):
        content = PrescriptionIssueContent.model_validate(
            {
                "starts_on": date(2026, 11, 20),
                "ends_on": date(2026, 11, 29),
                "items": [
                    item_payload(suggested_reminder_times=["08:00", "20:00"]),
                ],
            }
        )
        item = content.items[0]
        self.assertEqual(item.suggested_reminder_times, [time(8), time(20)])
        self.assertEqual(item.dose_text, "1 tablet")
        self.assertEqual(item.frequency, "twice daily")
        self.assertEqual(item.instructions, "Synthetic instructions; test data only.")

    def test_read_schema_exposes_suggestion_times_as_non_clinical_response_data(self):
        schema = PrescriptionItemRead.model_json_schema()
        self.assertIn("suggested_reminder_times", schema["properties"])
        self.assertEqual(
            schema["properties"]["suggested_reminder_times"]["items"]["type"], "string"
        )

    async def test_repository_persists_suggestion_times_with_the_item(self):
        self.assertIsNotNone(app)
        session = FakeSession()
        item = PrescriptionItemInput.model_validate(
            item_payload(suggested_reminder_times=["08:00", "20:00"])
        )
        records = await create_prescription_items(session, "prescription-id", [item])
        self.assertEqual(records, session.records)
        self.assertEqual(records[0].suggested_reminder_times, [time(8), time(20)])

    def test_shared_daily_frequency_mapping_matches_schedule_policy(self):
        self.assertEqual(daily_dose_count(" BID "), 2)
        self.assertEqual(daily_dose_count("twice  daily"), 2)
        self.assertIsNone(daily_dose_count("every 8 hours"))
        self.assertIsNone(daily_dose_count("once daily", is_prn=True))

    def test_only_doctor_source_orders_can_carry_clinician_suggestions(self):
        request = SimpleNamespace(state=SimpleNamespace(request_id="synthetic-request"))
        with_suggestions = PrescriptionInput(
            items=[item_payload(suggested_reminder_times=["08:00", "20:00"])]
        )
        without_suggestions = PrescriptionInput(items=[item_payload()])

        validate_reminder_suggestion_author(request, "doctor", with_suggestions)
        validate_reminder_suggestion_author(request, "patient", without_suggestions)
        with self.assertRaises(AuthenticationError) as caught:
            validate_reminder_suggestion_author(request, "patient", with_suggestions)
        self.assertEqual(caught.exception.status_code, 422)


POSTGRES_URL = os.getenv("ML178_TEST_DATABASE_URL")


@skipUnless(
    POSTGRES_URL,
    "Set ML178_TEST_DATABASE_URL to a migrated disposable PostgreSQL database",
)
class ReminderSuggestionPostgresTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine(POSTGRES_URL)
        self.addAsyncCleanup(self.engine.dispose)
        connection = await self.engine.connect()
        self.addAsyncCleanup(connection.close)
        transaction = await connection.begin()
        self.addAsyncCleanup(transaction.rollback)
        self.db = AsyncSession(
            bind=connection,
            expire_on_commit=False,
            join_transaction_mode="create_savepoint",
        )
        self.addAsyncCleanup(self.db.close)

        patient = User(
            firebase_uid=f"ml178-patient-{uuid4()}",
            display_name="ML-178 synthetic patient",
            status="active",
        )
        doctor = User(
            firebase_uid=f"ml178-doctor-{uuid4()}",
            display_name="ML-178 synthetic doctor",
            status="active",
        )
        self.db.add_all([patient, doctor])
        await self.db.flush()
        self.db.add(
            PatientProfile(
                user_id=patient.id,
                date_of_birth=date(1990, 1, 1),
                sex="female",
            )
        )
        await self.db.flush()
        now = datetime.now(UTC)
        self.prescription = Prescription(
            patient_user_id=patient.id,
            prescriber_user_id=doctor.id,
            source="doctor",
            created_by=doctor.id,
            status="active",
            issued_at=now,
            starts_on=now.date(),
            ends_on=now.date(),
        )
        self.db.add(self.prescription)
        await self.db.flush()

    async def test_suggestion_round_trips_without_changing_prescribed_directions(self):
        payload = PrescriptionItemInput.model_validate(
            item_payload(suggested_reminder_times=["20:00", "08:00"])
        )
        records = await create_prescription_items(self.db, self.prescription.id, [payload])
        item_id = records[0].id
        self.db.expire(records[0])
        stored = await self.db.scalar(
            select(PrescriptionItem)
            .where(PrescriptionItem.id == item_id)
            .execution_options(populate_existing=True)
        )

        self.assertEqual(stored.suggested_reminder_times, [time(8), time(20)])
        self.assertEqual(stored.dose_text, "1 tablet")
        self.assertEqual(stored.frequency, "twice daily")
        self.assertEqual(stored.instructions, "Synthetic instructions; test data only.")

    async def test_existing_item_without_suggestion_reads_empty_list(self):
        stored = PrescriptionItem(
            prescription_id=self.prescription.id,
            medicine_name_snapshot="Synthetic legacy medicine",
            dose_text="1 tablet",
            frequency="daily",
            instructions="Existing directions stay unchanged.",
            is_prn=False,
        )
        self.db.add(stored)
        await self.db.flush()
        await self.db.refresh(stored)

        self.assertEqual(stored.suggested_reminder_times, [])


@skipUnless(
    POSTGRES_URL,
    "Set ML178_TEST_DATABASE_URL to a migrated disposable PostgreSQL database",
)
class ReminderScheduleFlowPostgresTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine(POSTGRES_URL)
        self.addAsyncCleanup(self.engine.dispose)
        connection = await self.engine.connect()
        self.addAsyncCleanup(connection.close)
        transaction = await connection.begin()
        self.addAsyncCleanup(transaction.rollback)
        self.db = AsyncSession(
            bind=connection,
            expire_on_commit=False,
            join_transaction_mode="create_savepoint",
        )
        self.addAsyncCleanup(self.db.close)
        self.patient = await ml155.SchedulePostgresTests.user(self, "patient")
        self.doctor = await ml155.SchedulePostgresTests.user(self, "doctor")
        now = datetime.now(UTC).replace(microsecond=0)
        course_day = now.date()
        self.prescription = Prescription(
            patient_user_id=self.patient.id,
            prescriber_user_id=self.doctor.id,
            source="doctor",
            created_by=self.doctor.id,
            status="active",
            issued_at=now,
            starts_on=course_day,
            ends_on=course_day + timedelta(days=6),
        )
        self.db.add(self.prescription)
        await self.db.flush()
        self.item = PrescriptionItem(
            prescription_id=self.prescription.id,
            medicine_name_snapshot="ML-178 synthetic medicine",
            dose_text="1 tablet",
            route="oral",
            frequency="once daily",
            duration_days=7,
            instructions="Synthetic directions; reminder setup does not change them.",
            quantity=7,
            quantity_unit="tablet",
            is_prn=False,
            suggested_reminder_times=[time(8)],
        )
        self.db.add(self.item)
        await self.db.commit()
        self.actor = self.patient

        async def session():
            try:
                yield self.db
            finally:
                for row in list(self.db.identity_map.values()):
                    await self.db.refresh(row)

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
        self.client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
        self.addAsyncCleanup(self.client.aclose)

    async def test_prescription_to_confirmed_and_replaced_schedule_round_trip(self):
        prescription_path = f"/api/v1/patients/{self.patient.id}/prescriptions"
        response = await self.client.get(prescription_path, params={"page": 1, "page_size": 100})
        self.assertEqual(response.status_code, 200, response.text)
        item = response.json()["items"][0]["items"][0]
        self.assertEqual(item["id"], str(self.item.id))
        self.assertEqual(item["suggested_reminder_times"], ["08:00:00"])
        self.assertEqual(item["dose_text"], "1 tablet")
        self.assertEqual(item["frequency"], "once daily")
        self.assertEqual(
            item["instructions"],
            "Synthetic directions; reminder setup does not change them.",
        )

        now = datetime.now(UTC).replace(microsecond=0)
        zone = ZoneInfo("Asia/Colombo")
        end_date = self.prescription.ends_on + timedelta(days=1)
        body = {
            "prescription_item_id": str(self.item.id),
            "timezone": "Asia/Colombo",
            "starts_at": now.isoformat(),
            "ends_at": datetime.combine(end_date, time.min, zone).isoformat(),
            "times": ["08:00:00"],
            "confirmed": True,
        }
        schedules_path = f"/api/v1/patients/{self.patient.id}/medication-schedules"
        created = await self.client.post(schedules_path, json=body)
        self.assertEqual(created.status_code, 201, created.text)
        original = created.json()
        self.assertEqual(original["times"][0]["time_of_day"], "08:00:00")

        listed = await self.client.get(schedules_path, params={"page": 1, "page_size": 100})
        self.assertEqual(listed.status_code, 200, listed.text)
        self.assertEqual(listed.json()["items"][0]["schedule"]["id"], original["schedule"]["id"])

        replacement_body = {**body, "times": ["09:00:00"]}
        replacement_path = f"/api/v1/medication-schedules/{original['schedule']['id']}/replacement"
        replaced = await self.client.post(
            replacement_path,
            json=replacement_body,
            headers={"If-Match": str(original["schedule"]["version"])},
        )
        self.assertEqual(replaced.status_code, 201, replaced.text)
        successor = replaced.json()
        self.assertEqual(successor["schedule"]["previous_schedule_id"], original["schedule"]["id"])
        self.assertEqual(successor["times"][0]["time_of_day"], "09:00:00")

        refreshed = await self.client.get(schedules_path, params={"page": 1, "page_size": 100})
        self.assertEqual(refreshed.status_code, 200, refreshed.text)
        statuses = {
            row["schedule"]["id"]: row["schedule"]["status"] for row in refreshed.json()["items"]
        }
        self.assertEqual(statuses[original["schedule"]["id"]], "cancelled")
        self.assertEqual(statuses[successor["schedule"]["id"]], "active")


if __name__ == "__main__":
    unittest.main()
