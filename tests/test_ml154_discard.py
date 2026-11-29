"""PR82 regression: abandon linked drafts without losing history or blocking edits."""

import asyncio
from datetime import UTC, datetime
from unittest import TestCase, skipUnless
from unittest.mock import AsyncMock, patch
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.session import get_session
from app.main import app
from app.modules.prescriptions import lifecycle
from app.modules.prescriptions.core_models import Prescription, PrescriptionItem
from app.modules.prescriptions.lifecycle_models import PrescriptionLifecycleEvent
from app.modules.profiles.models import ProfessionalProfile
from tests import test_ml154_lifecycle_concurrency as races
from tests import test_ml154_lifecycle_contract as contract
from tests import test_ml154_lifecycle_postgres as lifecycle_tests
from tests.ml154_fixtures import URL, LifecycleFixture


class DiscardContractTests(TestCase):
    def setUp(self):
        contract.LifecycleContractTests.setUp(self)

    def test_reason_unknown_fields_queries_and_version_are_validated(self):
        with patch.object(lifecycle, "discard_draft", new_callable=AsyncMock) as discard:
            for body in [
                {},
                {"reason": " "},
                {"reason": None},
                {"reason": "x" * 1001},
                {"reason": "Review", "source": "patient"},
                {"reason": "Review", "issued_at": "2026-11-29"},
            ]:
                self.assertEqual(
                    self.client.post(self.root + "/discard", json=body).status_code, 422
                )
            self.assertEqual(
                self.client.post(
                    self.root + "/discard?status=draft", json={"reason": "Review"}
                ).status_code,
                422,
            )
            self.assertEqual(
                self.client.post(
                    self.root + "/discard", json={"reason": "Review"}, headers={"If-Match": "*"}
                ).status_code,
                422,
            )
            self.assertEqual(
                self.client.post(
                    self.root + "/discard",
                    content="{",
                    headers={"Content-Type": "application/json"},
                ).status_code,
                400,
            )
            discard.assert_not_awaited()

    def test_missing_identity_does_not_query_drafts(self):
        with patch.dict(app.dependency_overrides, {get_session: lambda: None}, clear=True):
            self.assertEqual(
                self.client.post(self.root + "/discard", json={"reason": "Review"}).status_code, 401
            )

    def test_schema_exposes_only_cleanup_metadata(self):
        spec = self.client.get("/openapi.json").json()
        operation = spec["paths"]["/api/v1/prescriptions/{prescription_id}/discard"]["post"]
        self.assertTrue(operation["security"])
        self.assertIn("201", operation["responses"])
        self.assertEqual(
            set(spec["components"]["schemas"]["PrescriptionDraftDiscardRead"]["properties"]),
            {"id", "status", "version"},
        )


@skipUnless(URL, "Set ML154_TEST_DATABASE_URL to a migrated disposable test database")
class DiscardPostgresTests(LifecycleFixture):
    async def linked(self, doctor=False):
        self.actor = self.doctor if doctor else self.patient
        response = await self.client.post(
            self.path + ("/reissues" if doctor else "/versions"), json=self.payload(doctor=doctor)
        )
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()

    async def discard(self, child, reason="Abandoned synthetic draft", headers=None):
        return await self.client.post(
            f"/api/v1/prescriptions/{child}/discard", json={"reason": reason}, headers=headers
        )

    async def events(self, child):
        return list(
            (
                await self.db.scalars(
                    select(PrescriptionLifecycleEvent).where(
                        PrescriptionLifecycleEvent.prescription_id == UUID(child)
                    )
                )
            ).all()
        )

    async def test_discard_retains_draft_items_history_audit_and_original_dependencies(self):
        original = (await self.client.get(self.path)).json()
        schedule, occurrences, share = await lifecycle_tests.LifecyclePostgresTests.make_dependents(
            self
        )
        child = await self.linked()
        cid = child["prescription"]["id"]
        result = await self.discard(cid)
        self.assertEqual(result.status_code, 201, result.text)
        self.assertEqual(result.json(), {"id": cid, "status": "cancelled", "version": 2})
        self.assertEqual(result.headers["Cache-Control"], "no-store")
        stored = (await self.client.get(f"/api/v1/prescriptions/{cid}")).json()
        self.assertIsNone(stored["prescription"]["issued_at"])
        self.assertEqual(stored["prescription"]["previous_prescription_id"], str(self.rx_id))
        self.assertEqual(stored["items"], child["items"])
        self.assertEqual({e["action"] for e in stored["lifecycle_events"]}, {"version", "discard"})
        self.assertEqual((await self.client.get(self.path)).json(), original)
        await self.db.refresh(schedule)
        await self.db.refresh(share)
        self.assertEqual(schedule.status, "active")
        self.assertEqual(share.status, "created")
        self.assertEqual(occurrences[2].status, "upcoming")
        replacement = await self.client.post(self.path + "/versions", json=self.payload())
        self.assertEqual(replacement.status_code, 201, replacement.text)
        self.assertNotEqual(replacement.json()["prescription"]["id"], cid)
        history = await self.client.get(self.path + "/history")
        self.assertEqual(history.json()["total"], 3)
        discarded = [r for r in history.json()["items"] if r["prescription"]["id"] == cid][0]
        self.assertEqual(len(discarded["lifecycle_events"]), 2)

    async def test_doctor_abandons_reissue_then_patient_versions_original(self):
        original = (await self.client.get(self.path)).json()
        child = await self.linked(doctor=True)
        cid = child["prescription"]["id"]
        # Ending/revoking the context must not trap the author's unpublished work.
        self.consult.ended_at = datetime.now(UTC)
        self.grant.status, self.grant.revoked_at = "revoked", datetime.now(UTC)
        await self.db.commit()
        # Clinical read is still denied after revocation.
        self.assertIn(
            (await self.client.get(f"/api/v1/prescriptions/{cid}")).status_code, [403, 404]
        )
        result = await self.discard(cid)
        self.assertEqual(result.status_code, 201, result.text)
        self.assertEqual(set(result.json()), {"id", "status", "version"})
        self.assertNotIn("patient_user_id", result.text)
        self.assertNotIn("Original dose", result.text)
        self.actor = self.patient
        self.assertEqual((await self.client.get(self.path)).json(), original)
        replacement = await self.client.post(self.path + "/versions", json=self.payload())
        self.assertEqual(replacement.status_code, 201, replacement.text)
        self.assertEqual(replacement.json()["prescription"]["source"], "patient")
        stored = await self.db.get(Prescription, UUID(cid))
        self.assertEqual(stored.source, "doctor")
        self.assertIsNone(stored.issued_at)
        self.assertEqual(stored.status, "cancelled")
        self.assertEqual(len(await self.events(cid)), 2)

    async def test_nonowner_patient_admin_and_other_patient_cannot_discard_doctor_work(self):
        child = await self.linked(doctor=True)
        for actor in [self.patient, self.other, self.admin]:
            self.actor = actor
            response = await self.discard(child["prescription"]["id"])
            self.assertEqual(response.status_code, 404, response.text)
        self.assertEqual(
            (await self.db.get(Prescription, UUID(child["prescription"]["id"]))).status, "draft"
        )

    async def test_current_owner_role_account_and_doctor_verification_required(self):
        from app.modules.identity.models import UserRole

        child = await self.linked(doctor=True)
        cid = child["prescription"]["id"]
        profile = await self.db.get(ProfessionalProfile, self.doctor.id)
        profile.verification_status = "pending"
        await self.db.commit()
        self.assertEqual((await self.discard(cid)).status_code, 403)
        profile.verification_status = "approved"
        role = await self.db.scalar(select(UserRole).where(UserRole.user_id == self.doctor.id))
        role.revoked_at = self.now
        await self.db.commit()
        self.assertEqual((await self.discard(cid)).status_code, 403)
        role.revoked_at = None
        self.doctor.status = "suspended"
        await self.db.commit()
        self.assertEqual((await self.discard(cid)).status_code, 403)
        self.assertEqual((await self.db.get(Prescription, UUID(cid))).status, "draft")

    async def test_retry_does_not_duplicate_history_and_stale_if_match_is_rejected(self):
        cid = (await self.linked())["prescription"]["id"]
        first = await self.discard(cid, headers={"If-Match": "1"})
        self.assertEqual(first.status_code, 201, first.text)
        retry = await self.discard(cid)
        self.assertEqual(retry.json(), first.json())
        self.assertEqual((await self.discard(cid, headers={"If-Match": "1"})).status_code, 409)
        self.assertEqual((await self.discard(cid, reason="Changed reason")).status_code, 409)
        self.assertEqual(len(await self.events(cid)), 2)

    async def test_issued_active_and_unlinked_records_are_not_discardable(self):
        self.assertEqual((await self.discard(str(self.rx_id))).status_code, 409)
        root = await self.make_rx(status="draft")
        await self.db.commit()
        self.assertEqual((await self.discard(str(root.id))).status_code, 409)
        child = (await self.linked())["prescription"]["id"]
        self.assertEqual(
            (await self.client.post(f"/api/v1/prescriptions/{child}/confirm")).status_code, 200
        )
        self.assertEqual((await self.discard(child)).status_code, 409)
        self.assertEqual((await self.db.get(Prescription, UUID(child))).status, "active")

    async def test_discarded_draft_can_never_be_confirmed_or_issued(self):
        child = (await self.linked())["prescription"]["id"]
        self.assertEqual((await self.discard(child)).status_code, 201)
        self.assertEqual(
            (await self.client.post(f"/api/v1/prescriptions/{child}/confirm")).status_code, 409
        )
        self.assertEqual(
            (await self.client.delete(f"/api/v1/prescriptions/{child}/draft")).status_code, 409
        )
        self.assertEqual(
            (
                await self.client.post(
                    f"/api/v1/prescriptions/{child}/versions", json=self.payload()
                )
            ).status_code,
            409,
        )
        # Doctor reissue follows the same state protection.
        doctor_child = (await self.linked(doctor=True))["prescription"]["id"]
        self.assertEqual((await self.discard(doctor_child)).status_code, 201)
        response = await self.client.post(f"/api/v1/prescriptions/{doctor_child}/issue")
        self.assertEqual(response.status_code, 409, response.text)

    async def test_audit_failure_rolls_back_discard_and_keeps_pending_slot(self):
        cid = (await self.linked())["prescription"]["id"]
        with patch.object(
            lifecycle, "append_event", side_effect=RuntimeError("private-discard-failure")
        ):
            response = await self.discard(cid)
        self.assertEqual(response.status_code, 500)
        self.assertNotIn("private-discard-failure", response.text)
        child = await self.db.get(Prescription, UUID(cid))
        self.assertEqual((child.status, child.version), ("draft", 1))
        self.assertIsNone(child.issued_at)
        self.assertEqual(len(await self.events(cid)), 1)
        self.assertEqual(
            (await self.client.post(self.path + "/versions", json=self.payload())).status_code, 409
        )
        self.assertEqual(self.rx.status, "active")

    async def test_unissued_root_cancellation_remains_forbidden_by_database(self):
        root = await self.make_rx(status="draft")
        await self.db.commit()
        with self.assertRaises(IntegrityError):
            async with self.db.begin_nested():
                root.status = "cancelled"
                await self.db.flush()
        await self.db.refresh(root)
        self.assertEqual(root.status, "draft")


@skipUnless(races.URL, "Set ML154_CONCURRENCY_DATABASE_URL to a dedicated disposable database")
class DiscardConcurrencyTests(races.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await races.LifecycleConcurrencyTests.asyncSetUp(self)
        created = await self.client.post(self.path + "/versions", json=self.body)
        self.assertEqual(created.status_code, 201, created.text)
        self.child = created.json()["prescription"]["id"]
        self.discard_path = f"/api/v1/prescriptions/{self.child}/discard"

    async def test_two_discards_commit_one_action(self):
        results = await asyncio.wait_for(
            asyncio.gather(
                *[
                    self.client.post(self.discard_path, json={"reason": "Abandoned draft"})
                    for _ in range(2)
                ]
            ),
            timeout=20,
        )
        self.assertEqual([r.status_code for r in results], [201, 201])
        self.assertEqual(results[0].json(), results[1].json())
        async with AsyncSession(self.engine) as db:
            count = await db.scalar(
                select(func.count())
                .select_from(PrescriptionLifecycleEvent)
                .where(
                    PrescriptionLifecycleEvent.prescription_id == UUID(self.child),
                    PrescriptionLifecycleEvent.action == "discard",
                )
            )
            self.assertEqual(count, 1)

    async def test_discard_and_confirmation_have_one_winner(self):
        discard, confirm = await asyncio.wait_for(
            asyncio.gather(
                self.client.post(self.discard_path, json={"reason": "Abandoned draft"}),
                self.client.post(f"/api/v1/prescriptions/{self.child}/confirm"),
            ),
            timeout=20,
        )
        self.assertIn((discard.status_code, confirm.status_code), [(201, 409), (409, 200)])
        async with AsyncSession(self.engine) as db:
            child = await db.get(Prescription, UUID(self.child))
            parent = await db.get(Prescription, self.rx.id)
            self.assertEqual(
                (parent.status, child.status),
                ("active", "cancelled") if discard.status_code == 201 else ("superseded", "active"),
            )

    async def test_discard_racing_new_version_creation_releases_slot(self):
        discard, create = await asyncio.wait_for(
            asyncio.gather(
                self.client.post(self.discard_path, json={"reason": "Abandoned draft"}),
                self.client.post(self.path + "/versions", json=self.body),
            ),
            timeout=20,
        )
        self.assertEqual(discard.status_code, 201, discard.text)
        self.assertIn(create.status_code, [201, 409])
        if create.status_code == 409:
            create = await self.client.post(self.path + "/versions", json=self.body)
        self.assertEqual(create.status_code, 201, create.text)
        async with AsyncSession(self.engine) as db:
            count = await db.scalar(
                select(func.count())
                .select_from(Prescription)
                .where(
                    Prescription.previous_prescription_id == self.rx.id,
                    Prescription.status == "draft",
                )
            )
            self.assertEqual(count, 1)
            original_item = await db.scalar(
                select(PrescriptionItem).where(PrescriptionItem.prescription_id == self.rx.id)
            )
            self.assertEqual(original_item.dose_text, "Original dose")
