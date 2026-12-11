from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

from fastapi.testclient import TestClient

from app.database.session import get_session
from app.main import app
from app.modules.identity.auth import get_current_user
from app.modules.identity.request_limits import require_authenticated_rate_limit
from app.modules.notifications import service
from app.modules.notifications.schemas import NotificationsRead, NotificationsReadPage


class NotificationsContractTests(TestCase):
    def setUp(self):
        self.actor = SimpleNamespace(id=uuid4(), status="active")
        overrides = patch.dict(
            app.dependency_overrides,
            {
                get_current_user: lambda: self.actor,
                require_authenticated_rate_limit: lambda: None,
                get_session: lambda: None,
            },
        )
        overrides.start()
        self.addCleanup(overrides.stop)
        self.client = TestClient(app, raise_server_exceptions=False)

    def test_paths_operation_ids_and_response_schemas_match_contract(self):
        schema = app.openapi()
        listing = schema["paths"]["/api/v1/me/notifications"]["get"]
        reading = schema["paths"]["/api/v1/notifications/{notification_id}/read"]["post"]

        self.assertEqual(listing["operationId"], "medilink_104")
        self.assertEqual(reading["operationId"], "medilink_105")
        self.assertEqual(
            listing["responses"]["200"]["content"]["application/json"]["schema"]["$ref"],
            "#/components/schemas/NotificationsReadPage",
        )
        self.assertEqual(
            reading["responses"]["200"]["content"]["application/json"]["schema"]["$ref"],
            "#/components/schemas/NotificationsRead",
        )
        self.assertEqual(
            {parameter["name"] for parameter in listing["parameters"]},
            {"page", "page_size", "unread"},
        )
        page = next(parameter for parameter in listing["parameters"] if parameter["name"] == "page")
        self.assertEqual(page["schema"]["minimum"], 1)
        self.assertNotIn("maximum", page["schema"])
        self.assertNotIn("requestBody", reading)

    def test_list_passes_filters_and_pagination_and_disables_caching(self):
        item = NotificationsRead(
            id=uuid4(),
            user_id=self.actor.id,
            notification_type="dose_reminder",
            title="Medication reminder",
            body="A scheduled medicine dose is due.",
            created_at="2026-11-28T10:00:00Z",
        )
        page = NotificationsReadPage(items=[item], page=2, page_size=7, total=11)
        with patch.object(
            service,
            "list_own_notifications",
            new_callable=AsyncMock,
            return_value=page,
        ) as list_notifications:
            response = self.client.get("/api/v1/me/notifications?unread=true&page=2&page_size=7")

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(response.json()["items"][0]["id"], str(item.id))
        self.assertEqual(response.json()["total"], 11)
        self.assertEqual(list_notifications.await_args.kwargs["unread"], True)
        self.assertEqual(list_notifications.await_args.kwargs["page"], 2)
        self.assertEqual(list_notifications.await_args.kwargs["page_size"], 7)

    def test_invalid_and_unknown_list_inputs_return_safe_validation_errors(self):
        with patch.object(service, "list_own_notifications", new_callable=AsyncMock) as listing:
            for query in ("?page=0", "?page_size=101", "?unread=maybe", "?other=true"):
                with self.subTest(query=query):
                    response = self.client.get("/api/v1/me/notifications" + query)
                    self.assertEqual(response.status_code, 422, response.text)
                    self.assertEqual(response.json()["code"], "VALIDATION_ERROR")
                    self.assertEqual(response.headers["Cache-Control"], "no-store")
            listing.assert_not_awaited()

    def test_read_route_returns_contract_projection(self):
        item = NotificationsRead(
            id=uuid4(),
            user_id=self.actor.id,
            notification_type="report_accepted",
            title="Report available",
            body="A report is available.",
            created_at="2026-11-28T10:00:00Z",
            read_at="2026-11-28T10:01:00Z",
        )
        with patch.object(
            service,
            "mark_notification_read",
            new_callable=AsyncMock,
            return_value=item,
        ) as mark_read:
            response = self.client.post(f"/api/v1/notifications/{item.id}/read")

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(response.json()["read_at"], "2026-11-28T10:01:00Z")
        self.assertEqual(mark_read.await_args.args[1].id, self.actor.id)
        self.assertEqual(mark_read.await_args.args[2], item.id)

    def test_malformed_notification_identifier_uses_safe_validation_shape(self):
        response = self.client.post("/api/v1/notifications/not-a-uuid/read")
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json()["code"], "VALIDATION_ERROR")
        self.assertNotIn("not-a-uuid", response.text)


class NotificationTriggerTests(IsolatedAsyncioTestCase):
    async def test_create_notification_executes_idempotent_insert(self):
        from app.modules.notifications.repository import create_notification

        session = SimpleNamespace(execute=AsyncMock())
        user_id = uuid4()
        related_id = uuid4()

        await create_notification(
            session,
            user_id=user_id,
            notification_type="prescription_share_claimed",
            title="Pharmacy is waiting for your confirmation",
            body="Claimed",
            related_type="prescription_share",
            related_id=related_id,
            dedupe_key=f"prescription_share_claimed:{related_id}",
        )

        session.execute.assert_awaited_once()

    async def test_clinical_record_notifies_only_when_doctor_adds_record(self):
        from app.modules.clinical_records import service as clinical_service

        patient_id = uuid4()
        doctor_id = uuid4()
        record_id = uuid4()
        body = SimpleNamespace(type="allergy")
        created = SimpleNamespace(id=record_id)
        db = SimpleNamespace(commit=AsyncMock(), rollback=AsyncMock())
        record_read = SimpleNamespace(id=record_id)

        with (
            patch.object(clinical_service, "access", AsyncMock(return_value=("doctor", None))),
            patch.object(clinical_service.repository, "insert_record", AsyncMock(return_value=created)),
            patch.object(clinical_service.ClinicalRecordRead, "model_validate", return_value=record_read),
            patch.object(clinical_service, "append_event", AsyncMock()),
            patch.object(clinical_service, "create_notification", AsyncMock()) as notify,
        ):
            await clinical_service.create_record(
                db, SimpleNamespace(id=doctor_id), patient_id, body, "req-1"
            )

        notify.assert_awaited_once()
        self.assertEqual(notify.await_args.kwargs["user_id"], patient_id)
        self.assertEqual(notify.await_args.kwargs["notification_type"], "clinical_record_added")

    async def test_sharing_claim_notifies_patient(self):
        from app.modules.prescriptions import sharing
        from datetime import UTC, datetime, timedelta

        now = datetime.now(UTC)
        patient_id = uuid4()
        pharmacist_id = uuid4()
        org_id = uuid4()
        share_id = uuid4()
        share = SimpleNamespace(
            id=share_id,
            patient_user_id=patient_id,
            status="created",
            claim_expires_at=now + timedelta(minutes=15),
            confirmed_access_expires_at=None,
            claimed_by=None,
            claimed_organization_id=None,
            claimed_at=None,
        )
        db = SimpleNamespace(
            scalar=AsyncMock(return_value=share_id),
            flush=AsyncMock(),
            commit=AsyncMock(),
            rollback=AsyncMock(),
        )
        request = MagicMock()
        actor = SimpleNamespace(id=pharmacist_id)
        payload = SimpleNamespace(organization_id=org_id, claim_token="tok-123")

        with (
            patch.object(sharing, "pharmacy_check", AsyncMock()),
            patch.object(sharing, "lock_share", AsyncMock(return_value=(SimpleNamespace(), share))),
            patch.object(sharing, "active_rx"),
            patch.object(sharing, "clock", AsyncMock(return_value=now)),
            patch.object(sharing, "audit", AsyncMock()),
            patch.object(sharing, "detail", AsyncMock(return_value=SimpleNamespace(id=share_id))),
            patch.object(sharing, "create_notification", AsyncMock()) as notify,
        ):
            await sharing.claim(db, actor, request, payload)

        notify.assert_awaited_once()
        self.assertEqual(notify.await_args.kwargs["user_id"], patient_id)
        self.assertEqual(notify.await_args.kwargs["notification_type"], "prescription_share_claimed")
        self.assertEqual(notify.await_args.kwargs["title"], "Pharmacy is waiting for your confirmation")
