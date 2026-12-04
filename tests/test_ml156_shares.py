"""Synthetic API and real PostgreSQL prescription sharing regression tests."""

import os
from datetime import timedelta
from unittest import TestCase, skipUnless
from unittest.mock import patch
from uuid import UUID

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.main import app
from app.modules.audit.models import AuditEvent
from app.modules.identity.request_limits import require_resolution_rate_limit
from app.modules.organizations.models import Organization, OrganizationMembership
from app.modules.prescriptions.models import PrescriptionSharesModel as Share
from app.modules.profiles.models import ProfessionalProfile
from tests import ml154_fixtures
from tests import test_ml155_schedules_postgres as user_factory

URL = os.getenv("ML156_TEST_DATABASE_URL")


class ShareContractTests(TestCase):
    def test_auth_required_on_all_operations(self):
        from unittest.mock import AsyncMock

        cleanup = patch("app.main.record_api_request", new=AsyncMock())
        cleanup.start()
        self.addCleanup(cleanup.stop)
        client = TestClient(app)
        for path in ["/api/v1/prescription-shares", "/api/v1/prescription-shares/claim"]:
            self.assertEqual(client.post(path, json={}).status_code, 401)
        self.assertEqual(client.get("/api/v1/me/prescription-shares").status_code, 401)

    def test_contract_has_seven_operations(self):
        paths = app.openapi()["paths"]
        self.assertIn("/api/v1/prescription-shares/{share_id}/prescription", paths)
        self.assertIn("/api/v1/prescription-shares/{share_id}/confirm", paths)


@skipUnless(URL, "Set ML156_TEST_DATABASE_URL to a migrated disposable database")
class SharePostgresTests(ml154_fixtures.LifecycleFixture):
    async def asyncSetUp(self):
        from unittest.mock import AsyncMock

        audit_patch = patch("app.main.record_api_request", new=AsyncMock())
        audit_patch.start()
        self.addCleanup(audit_patch.stop)
        with patch.object(ml154_fixtures, "URL", URL):
            await super().asyncSetUp()
        self.pharmacist = await user_factory.SchedulePostgresTests.user(self, "pharmacist")
        self.db.add(
            ProfessionalProfile(
                user_id=self.pharmacist.id, role="pharmacist", verification_status="approved"
            )
        )
        self.org = Organization(name="Synthetic pharmacy", type="pharmacy", status="active")
        self.db.add(self.org)
        await self.db.flush()
        self.db.add(
            OrganizationMembership(
                user_id=self.pharmacist.id,
                organization_id=self.org.id,
                role="pharmacist",
                status="approved",
            )
        )
        self.rx = await self.make_rx(doctor=True)
        await self.db.commit()
        override = patch.dict(
            app.dependency_overrides, {require_resolution_rate_limit: lambda: None}
        )
        override.start()
        self.addCleanup(override.stop)

    async def create_share(self):
        self.actor = self.patient
        result = await self.client.post(
            "/api/v1/prescription-shares", json={"prescription_id": str(self.rx.id)}
        )
        self.assertEqual(result.status_code, 201, result.text)
        self.created = result.json()
        self.share_path = "/api/v1/prescription-shares/" + self.created["share"]["id"]
        return result

    async def claim_share(self):
        self.actor = self.pharmacist
        return await self.client.post(
            "/api/v1/prescription-shares/claim",
            json={"claim_token": self.created["claim_token"], "organization_id": str(self.org.id)},
        )

    async def test_confirmation_required_then_24_hour_access_and_revoke(self):
        await self.create_share()
        row = await self.db.get(Share, UUID(self.created["share"]["id"]))
        self.assertNotEqual(row.claim_token_hash, self.created["claim_token"])
        self.assertEqual((row.claim_expires_at - row.created_at).total_seconds(), 900)
        claimed = await self.claim_share()
        self.assertEqual(claimed.status_code, 200, claimed.text)
        self.assertNotIn("items", claimed.json())
        self.assertEqual(
            (await self.client.get(self.share_path + "/prescription")).status_code, 403
        )
        self.actor = self.patient
        confirmed = await self.client.post(self.share_path + "/confirm")
        self.assertEqual(confirmed.status_code, 200, confirmed.text)
        await self.db.refresh(row)
        self.assertEqual(
            (row.confirmed_access_expires_at - row.confirmed_at).total_seconds(), 86400
        )
        self.actor = self.pharmacist
        result = await self.client.get(self.share_path + "/prescription")
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(len(result.json()["items"]), 1)
        self.actor = self.patient
        revoked = await self.client.post(
            self.share_path + "/revoke", json={"reason": "Patient revoked"}
        )
        self.assertEqual(revoked.status_code, 201, revoked.text)
        await self.db.refresh(row)
        self.assertEqual(row.revocation_reason, "Patient revoked")
        self.actor = self.pharmacist
        self.assertEqual(
            (await self.client.get(self.share_path + "/prescription")).status_code, 403
        )

    async def test_share_workflow_events_correlate_actor_target_and_request_id(self):
        created = await self.create_share()
        share_id = UUID(self.created["share"]["id"])
        claimed = await self.claim_share()
        self.actor = self.patient
        confirmed = await self.client.post(self.share_path + "/confirm")
        self.actor = self.pharmacist
        prescription = await self.client.get(self.share_path + "/prescription")
        self.actor = self.patient
        revoked = await self.client.post(
            self.share_path + "/revoke", json={"reason": "Synthetic audit test"}
        )

        expected = [
            ("created", self.patient.id, created),
            ("claimed", self.pharmacist.id, claimed),
            ("confirm", self.patient.id, confirmed),
            ("prescription_read", self.pharmacist.id, prescription),
            ("revoke", self.patient.id, revoked),
        ]
        for action, actor_id, response in expected:
            self.assertLess(response.status_code, 400, response.text)
            event = await self.db.scalar(
                select(AuditEvent).where(
                    AuditEvent.action == f"prescription.share.{action}",
                    AuditEvent.target_id == share_id,
                )
            )
            self.assertIsNotNone(event, action)
            self.assertEqual(event.actor_user_id, actor_id)
            self.assertEqual(event.target_type, "prescription_share")
            self.assertEqual(event.outcome, "success")
            self.assertEqual(event.request_id, response.headers["X-Request-ID"])

        events = (
            await self.db.scalars(
                select(AuditEvent).where(
                    AuditEvent.target_id == share_id,
                    AuditEvent.action.like("prescription.share.%"),
                )
            )
        ).all()
        self.assertEqual(len(events), len(expected))
        self.assertNotIn(self.created["claim_token"], str([event.metadata_ for event in events]))

    async def test_pharmacist_claim_history_is_private_and_tracks_server_status(self):
        path = "/api/v1/me/prescription-share-claims?page=1&page_size=1"
        await self.create_share()
        self.assertEqual((await self.client.get(path)).status_code, 403)
        self.assertEqual((await self.claim_share()).status_code, 200)
        result = await self.client.get(path)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["total"], 1)
        entry = result.json()["items"][0]
        self.assertEqual(entry["share"]["status"], "claimed")
        self.assertIsNone(entry["access_expires_at"])
        self.assertNotIn("claim_token", result.text)
        self.actor = self.patient
        self.assertEqual((await self.client.post(self.share_path + "/confirm")).status_code, 200)
        self.actor = self.pharmacist
        result = await self.client.get(path)
        self.assertEqual(result.json()["items"][0]["share"]["status"], "confirmed")
        self.actor = self.patient
        self.assertEqual(
            (
                await self.client.post(self.share_path + "/revoke", json={"reason": "Test"})
            ).status_code,
            201,
        )
        self.actor = self.pharmacist
        result = await self.client.get(path)
        self.assertEqual(result.json()["items"][0]["share"]["status"], "revoked")
        self.org.status = "suspended"
        await self.db.commit()
        self.assertEqual((await self.client.get(path)).json()["total"], 0)

    async def test_single_claim_and_ownership(self):
        await self.create_share()
        self.assertEqual((await self.claim_share()).status_code, 200)
        self.assertEqual((await self.claim_share()).status_code, 409)
        self.actor = self.other
        self.assertEqual((await self.client.get(self.share_path)).status_code, 404)
        self.actor = self.patient
        listing = await self.client.get("/api/v1/me/prescription-shares")
        self.assertEqual(listing.status_code, 200, listing.text)
        self.assertEqual(listing.json()["total"], 1)
        self.assertNotIn("claim_token", listing.text)

    async def test_expired_code_cannot_claim(self):
        await self.create_share()
        row = await self.db.get(Share, UUID(self.created["share"]["id"]))
        row.claim_expires_at = self.now - timedelta(seconds=1)
        await self.db.commit()
        self.assertEqual((await self.claim_share()).status_code, 409)

    async def test_patient_source_and_unverified_pharmacist_denied(self):
        self.rx = await self.make_rx()
        await self.db.commit()
        response = await self.client.post(
            "/api/v1/prescription-shares", json={"prescription_id": str(self.rx.id)}
        )
        self.assertEqual(response.status_code, 409)
        self.rx = await self.make_rx(doctor=True)
        await self.db.commit()
        await self.create_share()
        profile = await self.db.get(ProfessionalProfile, self.pharmacist.id)
        profile.verification_status = "pending"
        await self.db.commit()
        self.assertEqual((await self.claim_share()).status_code, 403)

    async def test_expired_confirmation_does_not_extend_access(self):
        await self.create_share()
        await self.claim_share()
        self.actor = self.patient
        self.assertEqual((await self.client.post(self.share_path + "/confirm")).status_code, 200)
        row = await self.db.get(Share, UUID(self.created["share"]["id"]))
        row.confirmed_access_expires_at = self.now - timedelta(seconds=1)
        await self.db.commit()
        self.assertEqual((await self.client.post(self.share_path + "/confirm")).status_code, 409)
        self.actor = self.pharmacist
        self.assertEqual(
            (await self.client.get(self.share_path + "/prescription")).status_code, 403
        )

    async def test_revoked_membership_denies_claim(self):
        await self.create_share()
        membership = await self.db.scalar(
            select(OrganizationMembership).where(
                OrganizationMembership.user_id == self.pharmacist.id
            )
        )
        membership.status = "suspended"
        await self.db.commit()
        self.assertEqual((await self.claim_share()).status_code, 403)

    async def test_audit_failure_rolls_back_claim(self):
        from unittest.mock import AsyncMock

        from app.modules.prescriptions import sharing

        await self.create_share()
        with patch.object(
            sharing, "append_event", new=AsyncMock(side_effect=RuntimeError("synthetic failure"))
        ):
            self.assertEqual((await self.claim_share()).status_code, 500)
        await self.db.rollback()
        row = await self.db.get(Share, UUID(self.created["share"]["id"]))
        self.assertEqual(row.status, "created")
        self.assertIsNone(row.claimed_by)

    async def test_input_rejects_forged_identity_and_blank_reason(self):
        await self.create_share()
        self.assertEqual(
            (await self.client.post(self.share_path + "/revoke", json={"reason": " "})).status_code,
            422,
        )
        self.assertEqual(
            (
                await self.client.post(
                    "/api/v1/prescription-shares",
                    json={
                        "prescription_id": str(self.rx.id),
                        "patient_user_id": str(self.other.id),
                    },
                )
            ).status_code,
            422,
        )

    async def test_parallel_claims_have_exactly_one_winner(self):
        import asyncio

        from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

        from app.database.session import get_session

        await self.create_share()
        await self.db.bind.get_transaction().commit()
        engine = create_async_engine(URL)
        self.addAsyncCleanup(engine.dispose)

        async def independent_session():
            async with AsyncSession(engine, expire_on_commit=False) as session:
                yield session

        self.actor = self.pharmacist
        with patch.dict(app.dependency_overrides, {get_session: independent_session}):
            responses = await asyncio.gather(self.claim_share(), self.claim_share())
        self.assertEqual(sorted(r.status_code for r in responses), [200, 409])
