"""ML-169 contract, PostgreSQL transactions and independent-connection races."""

import asyncio
import os
from datetime import timedelta
from unittest import TestCase, skipUnless
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.database.session import get_session
from app.main import app
from app.modules.audit.models import AuditEvent
from app.modules.dispensing import service
from app.modules.dispensing.models import DispensingEventsModel as Event
from app.modules.dispensing.schemas import DispenseInput
from app.modules.identity.auth import get_current_user
from app.modules.identity.models import UserRole
from app.modules.identity.request_limits import require_authenticated_rate_limit
from app.modules.organizations.models import Organization, OrganizationMembership
from app.modules.prescriptions.models import PrescriptionSharesModel as Share
from app.modules.profiles.models import ProfessionalProfile
from tests import ml154_fixtures
from tests import test_ml155_schedules_postgres as user_factory

URL = os.getenv("ML169_TEST_DATABASE_URL")


class DispensingContractTests(TestCase):
    def test_unknown_queries_and_invalid_headers_stop_before_writes(self):
        overrides = {
            get_current_user: lambda: object(),
            get_session: lambda: None,
            require_authenticated_rate_limit: lambda: None,
        }
        body = dict(
            share_id=str(uuid4()),
            organization_id=str(uuid4()),
            items=[dict(prescription_item_id=str(uuid4()), quantity=2, quantity_unit="tablet")],
        )
        with (
            patch.dict(app.dependency_overrides, overrides),
            patch("app.main.record_api_request", new=AsyncMock()),
            patch.object(service, "create", new_callable=AsyncMock) as create,
            patch.object(service, "reverse", new_callable=AsyncMock) as reverse,
            patch.object(service, "own_history", new_callable=AsyncMock) as own_history,
            patch.object(service, "patient_history", new_callable=AsyncMock) as patient_history,
        ):
            client = TestClient(app)
            for path in (
                "/api/v1/me/dispensing-events?source=x",
                f"/api/v1/patients/{uuid4()}/dispensing-events?source=x",
            ):
                response = client.get(path)
                self.assertEqual(response.status_code, 422, response.text)
                self.assertEqual(response.json()["code"], "VALIDATION_ERROR")
                self.assertIn("request_id", response.json())
            for headers in ({}, {"Idempotency-Key": "short"}, {"Idempotency-Key": "        "}):
                response = client.post("/api/v1/dispensing-events", json=body, headers=headers)
                self.assertEqual(response.status_code, 422, response.text)
            response = client.post(
                "/api/v1/dispensing-events?force=true",
                json=body,
                headers={"Idempotency-Key": "ml169-query-test"},
            )
            self.assertEqual(response.status_code, 422)
            response = client.post(
                f"/api/v1/dispensing-events/{uuid4()}/reversal",
                json={"reason": "  "},
                headers={"Idempotency-Key": "ml169-reason-test"},
            )
            self.assertEqual(response.status_code, 422)
            response = client.post(
                "/api/v1/dispensing-events",
                content="{",
                headers={"Idempotency-Key": "ml169-json-test", "Content-Type": "application/json"},
            )
            self.assertEqual(response.status_code, 400, response.text)
            for function in (create, reverse, own_history, patient_history):
                function.assert_not_awaited()

    def test_all_four_operations_match_contract(self):
        paths = app.openapi()["paths"]
        expected = [
            ("/api/v1/dispensing-events", "post", "085"),
            ("/api/v1/me/dispensing-events", "get", "086"),
            ("/api/v1/patients/{patient_id}/dispensing-events", "get", "087"),
            ("/api/v1/dispensing-events/{event_id}/reversal", "post", "088"),
        ]
        for path, method, identifier in expected:
            operation = paths[path][method]
            self.assertEqual(operation["operationId"], "medilink_" + identifier)
            for status in ("401", "403", "404", "409", "422", "429", "500"):
                self.assertIn(status, operation["responses"])
            if method == "post":
                key = next(p for p in operation["parameters"] if p["name"] == "Idempotency-Key")
                self.assertTrue(key["required"])

    def test_auth_required_for_all_operations(self):
        with patch("app.main.record_api_request", new=AsyncMock()):
            client = TestClient(app)
            for method, path in [
                ("post", "/api/v1/dispensing-events"),
                ("get", "/api/v1/me/dispensing-events"),
                ("get", f"/api/v1/patients/{uuid4()}/dispensing-events"),
                ("post", f"/api/v1/dispensing-events/{uuid4()}/reversal"),
            ]:
                self.assertEqual(getattr(client, method)(path).status_code, 401)

    def test_invalid_quantities_duplicates_and_forged_fields(self):
        base = dict(
            share_id=str(uuid4()),
            organization_id=str(uuid4()),
            items=[
                dict(
                    prescription_item_id=str(uuid4()),
                    quantity=1,
                    quantity_unit="tablet",
                )
            ],
        )
        for quantity in (0, -1, 0.5, "NaN", "Infinity", True, 1000000000):
            with self.subTest(quantity=quantity), self.assertRaises(ValidationError):
                DispenseInput.model_validate(
                    {**base, "items": [{**base["items"][0], "quantity": quantity}]}
                )
        for unit, quantity in [("mg", 1), ("capsule", 1.5), ("mL", 0.0001)]:
            with self.subTest(unit=unit), self.assertRaises(ValidationError):
                DispenseInput.model_validate(
                    {
                        **base,
                        "items": [
                            {**base["items"][0], "quantity_unit": unit, "quantity": quantity}
                        ],
                    }
                )
        for update in (
            {"items": base["items"] * 2},
            {"items": []},
            {"patient_user_id": str(uuid4())},
            {"items": base["items"] * 101},
        ):
            with self.assertRaises(ValidationError):
                DispenseInput.model_validate({**base, **update})
        valid = DispenseInput.model_validate(
            {**base, "items": [{**base["items"][0], "quantity_unit": "mL", "quantity": 0.125}]}
        )
        self.assertEqual(str(valid.items[0].quantity), "0.125")


@skipUnless(URL, "Set ML169_TEST_DATABASE_URL to a migrated disposable PostgreSQL database")
class DispensingPostgresTests(ml154_fixtures.LifecycleFixture):
    async def asyncSetUp(self):
        with patch.object(ml154_fixtures, "URL", URL):
            await super().asyncSetUp()
        cleanup = patch("app.main.record_api_request", new=AsyncMock())
        cleanup.start()
        self.addCleanup(cleanup.stop)
        self.pharmacist = await user_factory.SchedulePostgresTests.user(self, "pharmacist")
        self.db.add(
            ProfessionalProfile(
                user_id=self.pharmacist.id, role="pharmacist", verification_status="approved"
            )
        )
        self.org = Organization(name="ML169 synthetic pharmacy", type="pharmacy", status="active")
        self.db.add(self.org)
        await self.db.flush()
        self.membership = OrganizationMembership(
            user_id=self.pharmacist.id,
            organization_id=self.org.id,
            role="pharmacist",
            status="approved",
        )
        self.db.add(self.membership)
        self.rx = await self.make_rx(doctor=True)
        self.item = await self.first_item(self.rx.id)
        self.share = Share(
            id=uuid4(),
            prescription_id=self.rx.id,
            patient_user_id=self.patient.id,
            claim_token_hash=uuid4().hex,
            status="confirmed",
            claim_expires_at=self.now + timedelta(minutes=15),
            claimed_by=self.pharmacist.id,
            claimed_organization_id=self.org.id,
            claimed_at=self.now,
            confirmed_at=self.now,
            confirmed_access_expires_at=self.now + timedelta(hours=24),
        )
        self.db.add(self.share)
        await self.db.commit()
        self.actor = self.pharmacist
        self.history_path = f"/api/v1/patients/{self.patient.id}/dispensing-events"

    def dispensing_body(self, quantity=2, **updates):
        return dict(
            share_id=str(self.share.id),
            organization_id=str(self.org.id),
            items=[
                dict(
                    prescription_item_id=str(self.item.id),
                    quantity=quantity,
                    quantity_unit=self.item.quantity_unit,
                )
            ],
            **updates,
        )

    async def save(self, quantity=2, key="ml169-save-001", body=None):
        return await self.client.post(
            "/api/v1/dispensing-events",
            json=body if body is not None else self.dispensing_body(quantity),
            headers={"Idempotency-Key": key},
        )

    async def reversal(self, event_id, key="ml169-reverse-001", reason="Synthetic correction"):
        return await self.client.post(
            f"/api/v1/dispensing-events/{event_id}/reversal",
            json={"reason": reason},
            headers={"Idempotency-Key": key},
        )

    async def event_count(self):
        return await self.db.scalar(
            select(func.count()).select_from(Event).where(Event.prescription_id == self.rx.id)
        )

    async def test_partial_complete_and_overfill_without_clinical_completion(self):
        first = await self.save(2)
        self.assertEqual(first.status_code, 201, first.text)
        self.assertIsInstance(first.json()["items"][0]["quantity"], (int, float))
        self.assertNotIn("request_key", first.text)
        self.assertIn("no-store", first.headers["Cache-Control"])
        self.assertEqual((await self.save(5, "ml169-overfill")).json()["code"], "QUANTITY_EXCEEDED")
        self.assertEqual((await self.save(4, "ml169-complete")).status_code, 201)
        self.assertEqual((await self.save(1, "ml169-overfill2")).status_code, 409)
        await self.db.refresh(self.rx)
        self.assertEqual(self.rx.status, "active")
        self.assertEqual(await self.event_count(), 2)
        projection = await self.client.get(
            f"/api/v1/prescription-shares/{self.share.id}/prescription"
        )
        self.assertEqual(float(projection.json()["items"][0]["remaining_quantity"]), 0)

    async def test_replay_and_conflict_keep_one_event_and_audit(self):
        first = await self.save()
        self.assertEqual(first.status_code, 201, first.text)
        self.assertEqual((await self.save()).json(), first.json())
        changed = await self.save(3)
        self.assertEqual(changed.status_code, 409, changed.text)
        self.assertEqual(changed.json()["code"], "IDEMPOTENCY_CONFLICT")
        self.assertEqual(await self.event_count(), 1)
        audits = await self.db.scalar(
            select(func.count())
            .select_from(AuditEvent)
            .where(
                AuditEvent.target_id == UUID(first.json()["event"]["id"]),
                AuditEvent.action == "dispensing.created",
            )
        )
        self.assertEqual(audits, 1)
        event_audit = await self.db.scalar(
            select(AuditEvent).where(
                AuditEvent.target_id == UUID(first.json()["event"]["id"]),
                AuditEvent.action == "dispensing.created",
            )
        )
        self.assertEqual(event_audit.actor_user_id, self.pharmacist.id)
        self.assertEqual(event_audit.target_type, "dispensing_event")
        self.assertEqual(event_audit.outcome, "success")
        self.assertEqual(event_audit.request_id, first.headers["X-Request-ID"])

    async def test_whole_reversal_once_and_replacement_restores_remaining(self):
        original = await self.save(6)
        event_id = original.json()["event"]["id"]
        reversed_event = await self.reversal(event_id)
        self.assertEqual(reversed_event.status_code, 201, reversed_event.text)
        self.assertEqual(reversed_event.json()["event"]["reversal_of_id"], event_id)
        self.assertEqual(reversed_event.json()["event"]["reason"], "Synthetic correction")
        self.assertEqual(reversed_event.json()["items"][0]["quantity"], 6)
        self.assertEqual((await self.reversal(event_id)).json(), reversed_event.json())
        self.assertEqual((await self.reversal(event_id, key="ml169-another-key")).status_code, 409)
        self.assertEqual(
            (await self.reversal(reversed_event.json()["event"]["id"])).status_code, 409
        )
        self.assertEqual((await self.save(6, "ml169-replacement")).status_code, 201)
        self.assertEqual(await self.event_count(), 3)
        reversal_audit = await self.db.scalar(
            select(AuditEvent).where(
                AuditEvent.target_id == UUID(reversed_event.json()["event"]["id"]),
                AuditEvent.action == "dispensing.reversed",
            )
        )
        self.assertEqual(reversal_audit.actor_user_id, self.pharmacist.id)
        self.assertEqual(reversal_audit.target_type, "dispensing_event")
        self.assertEqual(reversal_audit.outcome, "success")
        self.assertEqual(reversal_audit.request_id, reversed_event.headers["X-Request-ID"])
        retained = await self.db.get(Event, UUID(event_id))
        self.assertIsNone(retained.reversal_of_id)
        self.assertIsNone(retained.reason)

    async def test_expiry_allows_minimal_history_and_reversal_but_denies_save_and_replay(self):
        original = await self.save()
        self.share.confirmed_access_expires_at = self.now - timedelta(seconds=1)
        await self.db.commit()
        result = await self.client.get("/api/v1/me/dispensing-events")
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(
            set(result.json()["items"][0]),
            {
                "id",
                "prescription_reference",
                "organization_id",
                "dispensed_at",
                "reversal_of_id",
                "reason",
                "items",
            },
        )
        self.assertNotIn("medicine", result.text)
        self.assertEqual((await self.save()).status_code, 403)
        reverse = await self.reversal(original.json()["event"]["id"])
        self.assertEqual(reverse.status_code, 201, reverse.text)
        history = await self.client.get("/api/v1/me/dispensing-events")
        self.assertEqual(history.status_code, 200, history.text)
        by_id = {event["id"]: event for event in history.json()["items"]}
        original_id = original.json()["event"]["id"]
        persisted_reversal = by_id[reverse.json()["event"]["id"]]
        self.assertEqual(persisted_reversal["reversal_of_id"], original_id)
        self.assertEqual(persisted_reversal["reason"], "Synthetic correction")
        self.assertIsNone(by_id[original_id]["reason"])
        self.assertNotIn("notes", persisted_reversal)
        self.assertEqual((await self.save(key="ml169-after-expiry")).status_code, 403)

    async def test_patient_and_doctor_history_permission_pagination(self):
        await self.save()
        await self.save(1, "ml169-second")
        for actor in (self.patient, self.doctor):
            self.actor = actor
            response = await self.client.get(self.history_path + "?page_size=1")
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["total"], 2)
            second = await self.client.get(self.history_path + "?page=2&page_size=1")
            self.assertNotEqual(
                response.json()["items"][0]["event"]["id"], second.json()["items"][0]["event"]["id"]
            )
        self.grant.revoked_at = self.now
        self.grant.status = "revoked"
        await self.db.commit()
        self.assertEqual((await self.client.get(self.history_path)).status_code, 404)
        for actor in (self.other, self.admin, self.pharmacist):
            self.actor = actor
            self.assertEqual((await self.client.get(self.history_path)).status_code, 404)

    async def test_current_access_and_prescription_state_rechecked(self):
        for field, value in [
            ("status", "revoked"),
            ("status", "claimed"),
            ("claimed_organization_id", uuid4()),
            ("claimed_by", self.other.id),
        ]:
            previous = getattr(self.share, field)
            # The random pharmacy is a FK; use a second real pharmacy instead.
            if field == "claimed_organization_id":
                org = Organization(
                    name="Other synthetic pharmacy", type="pharmacy", status="active"
                )
                self.db.add(org)
                await self.db.flush()
                value = org.id
            setattr(self.share, field, value)
            self.share.revoked_at = self.now if self.share.status == "revoked" else None
            await self.db.commit()
            response = await self.save()
            self.assertIn(response.status_code, (403, 404), response.text)
            setattr(self.share, field, previous)
            self.share.revoked_at = None
            await self.db.commit()
        for state in ("draft", "cancelled", "discontinued", "completed", "superseded"):
            self.rx.status = state
            await self.db.commit()
            response = await self.save()
            self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(await self.event_count(), 0)

    async def test_pending_suspended_and_revoked_membership_denied(self):
        profile = await self.db.get(ProfessionalProfile, self.pharmacist.id)
        for obj, field, value in [
            (profile, "verification_status", "pending"),
            (self.pharmacist, "status", "suspended"),
            (self.membership, "status", "suspended"),
            (self.org, "status", "suspended"),
        ]:
            previous = getattr(obj, field)
            setattr(obj, field, value)
            await self.db.commit()
            self.assertEqual((await self.save()).status_code, 403)
            setattr(obj, field, previous)
            await self.db.commit()
        role = await self.db.scalar(select(UserRole).where(UserRole.user_id == self.pharmacist.id))
        role.revoked_at = self.now
        await self.db.commit()
        self.assertEqual((await self.save()).status_code, 403)

    async def test_foreign_items_units_validation_and_failed_key_reuse(self):
        bad = self.dispensing_body()
        bad["items"][0]["quantity_unit"] = "capsule"
        self.assertEqual((await self.save(body=bad)).status_code, 422)
        bad["items"][0]["quantity_unit"] = "tablet"
        bad["items"][0]["prescription_item_id"] = str(uuid4())
        self.assertEqual((await self.save(body=bad)).status_code, 422)
        self.assertEqual((await self.save()).status_code, 201)
        self.assertEqual(await self.event_count(), 1)

    async def test_audit_and_replay_storage_failure_roll_back_all_writes(self):
        for target in ("append_event", "save_success"):
            with patch.object(
                service, target, new=AsyncMock(side_effect=RuntimeError("synthetic"))
            ):
                response = await self.save()
                self.assertEqual(response.status_code, 500, response.text)
            self.assertEqual(await self.event_count(), 0)
        self.assertEqual((await self.save()).status_code, 201)

    async def test_reason_keys_unknown_fields_and_queries(self):
        original = await self.save()
        event_id = original.json()["event"]["id"]
        self.assertEqual((await self.reversal(event_id, reason="   ")).status_code, 422)
        for headers in ({}, {"Idempotency-Key": "short"}, {"Idempotency-Key": "        "}):
            response = await self.client.post(
                "/api/v1/dispensing-events", json=self.dispensing_body(), headers=headers
            )
            self.assertEqual(response.status_code, 422, response.text)
        for path in ("/api/v1/me/dispensing-events?patient_id=x", self.history_path + "?source=x"):
            self.assertEqual((await self.client.get(path)).status_code, 422)
        response = await self.client.post(
            "/api/v1/dispensing-events?force=true",
            json=self.dispensing_body(),
            headers={"Idempotency-Key": "ml169-query"},
        )
        self.assertEqual(response.status_code, 422)

    async def test_other_pharmacist_cannot_reverse_or_see_history(self):
        result = await self.save()
        self.actor = self.patient
        self.assertEqual((await self.reversal(result.json()["event"]["id"])).status_code, 404)
        self.actor = self.pharmacist
        self.membership.status = "suspended"
        await self.db.commit()
        self.assertEqual((await self.reversal(result.json()["event"]["id"])).status_code, 403)
        self.assertEqual((await self.client.get("/api/v1/me/dispensing-events")).status_code, 403)

    async def race(self, calls):
        await self.db.bind.get_transaction().commit()
        engine = create_async_engine(URL)
        self.addAsyncCleanup(engine.dispose)

        async def independent_session():
            async with AsyncSession(engine, expire_on_commit=False) as session:
                yield session

        with patch.dict(app.dependency_overrides, {get_session: independent_session}):
            return await asyncio.gather(*(call() for call in calls))

    async def test_parallel_saves_cannot_overfill(self):
        results = await self.race(
            [lambda: self.save(4, "ml169-race-one"), lambda: self.save(4, "ml169-race-two")]
        )
        self.assertEqual(
            sorted(r.status_code for r in results), [201, 409], [r.text for r in results]
        )

    async def test_parallel_identical_retries_return_one_event(self):
        results = await self.race([lambda: self.save(), lambda: self.save()])
        self.assertEqual([r.status_code for r in results], [201, 201], [r.text for r in results])
        self.assertEqual(results[0].json(), results[1].json())

    async def test_parallel_reversals_have_one_winner(self):
        result = await self.save()
        event_id = result.json()["event"]["id"]
        results = await self.race(
            [
                lambda: self.reversal(event_id, "ml169-reverse-one"),
                lambda: self.reversal(event_id, "ml169-reverse-two"),
            ]
        )
        self.assertEqual(
            sorted(r.status_code for r in results), [201, 409], [r.text for r in results]
        )
