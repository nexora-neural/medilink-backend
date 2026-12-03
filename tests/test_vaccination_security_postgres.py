"""ML-126 security, retained writes, retry and real concurrent transaction checks."""

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.database.session import get_session
from app.modules.audit.models import ApiIdempotencyRecord, AuditEvent
from app.modules.consent.models import AccessGrant
from app.modules.consultations.models import Consultation
from app.modules.vaccinations import repository, service
from app.modules.vaccinations.models import Vaccination
from tests import test_vaccination_history_postgres as fixtures


class VaccinationSecurityPostgresTests(fixtures.VaccinationHistoryPostgresTests):
    def payload(self):
        return {
            "consultation_id": str(self.consultation_id),
            "vaccine_name": "Tetanus",
            "administered_on": "2026-01-10",
            "dose_details": "Dose 1",
        }

    async def create_original(self):
        response = await self.client.post(self.patient_path, json=self.payload())
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()

    async def state(self):
        records = await self.db.scalar(
            select(func.count())
            .select_from(Vaccination)
            .where(Vaccination.patient_user_id == self.patient_id)
        )
        audits = await self.db.scalar(
            select(func.count())
            .select_from(AuditEvent)
            .where(
                AuditEvent.actor_user_id == self.doctor_id,
                AuditEvent.action.in_(["vaccination.created", "vaccination.corrected"]),
            )
        )
        retries = await self.db.scalar(
            select(func.count())
            .select_from(ApiIdempotencyRecord)
            .where(ApiIdempotencyRecord.actor_id == self.doctor_id)
        )
        await self.db.commit()
        return records, audits, retries

    async def assert_denied_writes(self, restriction):
        original = await self.create_original()
        before = await self.state()
        if restriction == "ended":
            await self.db.execute(
                update(Consultation)
                .where(Consultation.id == self.consultation_id)
                .values(ended_at=datetime.now(UTC))
            )
        else:
            grant_id = (
                select(Consultation.grant_id)
                .where(Consultation.id == self.consultation_id)
                .scalar_subquery()
            )
            values = (
                {"expires_at": datetime.now(UTC) - timedelta(minutes=1)}
                if restriction == "expired"
                else {"status": "revoked", "revoked_at": datetime.now(UTC)}
            )
            await self.db.execute(
                update(AccessGrant).where(AccessGrant.id == grant_id).values(**values)
            )
        await self.db.commit()
        responses = [
            await self.client.post(self.patient_path, json=self.payload()),
            await self.client.post(
                f"/api/v1/vaccinations/{original['id']}/versions",
                json=self.payload() | {"reason": "Denied correction"},
                headers={"Idempotency-Key": "ml126-denied-write"},
            ),
        ]
        for response in responses:
            self.assertEqual(response.status_code, 404, response.text)
            self.assertEqual(response.json()["code"], "RESOURCE_NOT_FOUND")
        self.assertEqual(await self.state(), before)

    async def test_expired_grant_denies_create_and_correction(self):
        await self.assert_denied_writes("expired")

    async def test_revoked_grant_denies_create_and_correction(self):
        await self.assert_denied_writes("revoked")

    async def test_ended_consultation_denies_create_and_correction(self):
        await self.assert_denied_writes("ended")

    async def test_replay_conflict_audit_and_retained_original(self):
        original = await self.create_original()
        path = f"/api/v1/vaccinations/{original['id']}/versions"
        payload = self.payload() | {"vaccine_name": "Corrected Tetanus", "reason": "Typo"}
        headers = {"Idempotency-Key": "ml126-security-replay"}
        first = await self.client.post(path, json=payload, headers=headers)
        self.assertEqual(first.status_code, 201, first.text)
        self.assertEqual(await self.state(), (2, 2, 1))
        replay = await self.client.post(path, json=payload, headers=headers)
        self.assertEqual(replay.status_code, 201, replay.text)
        self.assertEqual(first.json(), replay.json())
        self.assertEqual(await self.state(), (2, 2, 1))
        conflict = await self.client.post(
            path, json=payload | {"reason": "Different reason"}, headers=headers
        )
        self.assertEqual(conflict.status_code, 409, conflict.text)
        self.assertEqual(conflict.json()["code"], "IDEMPOTENCY_CONFLICT")
        self.assertEqual(await self.state(), (2, 2, 1))
        rows = (
            (
                await self.db.execute(
                    select(
                        Vaccination.id,
                        Vaccination.vaccine_name,
                        Vaccination.status,
                        Vaccination.supersedes_id,
                        Vaccination.correction_reason,
                    ).where(Vaccination.patient_user_id == self.patient_id)
                )
            )
            .mappings()
            .all()
        )
        by_id = {str(row["id"]): row for row in rows}
        self.assertEqual(by_id[original["id"]]["vaccine_name"], "Tetanus")
        self.assertEqual(by_id[original["id"]]["status"], "superseded")
        replacement = by_id[first.json()["id"]]
        self.assertEqual(replacement["supersedes_id"], UUID(original["id"]))
        self.assertEqual(replacement["status"], "active")
        self.assertEqual(replacement["correction_reason"], "Typo")
        events = (
            await self.db.scalars(
                select(AuditEvent).where(
                    AuditEvent.actor_user_id == self.doctor_id,
                    AuditEvent.action.in_(["vaccination.created", "vaccination.corrected"]),
                )
            )
        ).all()
        self.assertEqual(len(events), 2)
        by_action = {event.action: event for event in events}
        for action, target in [
            ("vaccination.created", original["id"]),
            ("vaccination.corrected", first.json()["id"]),
        ]:
            event = by_action[action]
            self.assertEqual(str(event.target_id), target)
            self.assertEqual(event.target_type, "vaccination")
            self.assertEqual(event.outcome, "success")
            self.assertTrue(event.request_id)
            self.assertEqual(event.metadata_["source"], "doctor")
        self.assertEqual(
            by_action["vaccination.corrected"].metadata_["supersedes_id"], original["id"]
        )
        await self.db.commit()

    async def test_audit_failure_rolls_back_create_and_correction(self):
        original = await self.create_original()
        before = await self.state()
        with patch.object(
            service, "append_event", side_effect=RuntimeError("synthetic audit failure")
        ):
            created = await self.client.post(self.patient_path, json=self.payload())
            corrected = await self.client.post(
                f"/api/v1/vaccinations/{original['id']}/versions",
                json=self.payload() | {"reason": "Must roll back"},
                headers={"Idempotency-Key": "ml126-audit-rollback"},
            )
        for response in (created, corrected):
            self.assertEqual(response.status_code, 500, response.text)
        self.assertEqual(await self.state(), before)
        status = await self.db.scalar(
            select(Vaccination.status).where(Vaccination.id == UUID(original["id"]))
        )
        self.assertEqual(status, "active")
        await self.db.commit()

    async def test_real_concurrent_corrections_have_single_winner(self):
        # Only run via the supplied disposable-database runner: concurrent
        # connections need committed fixture rows, unlike savepoint tests.
        import os

        if os.getenv("ML126_DISPOSABLE_DATABASE") != "1":
            self.skipTest("Use disposable-database runner for committed concurrent fixtures")
        original = await self.create_original()
        await self.transaction.commit()
        sessions = async_sessionmaker(self.engine, expire_on_commit=False)

        async def independent_session():
            async with sessions() as db:
                yield db

        acquired = asyncio.Event()
        competitor_started = asyncio.Event()
        real_lock = repository.lock_vaccination

        async def coordinated_lock(db, record_id):
            if acquired.is_set():
                competitor_started.set()
                return await real_lock(db, record_id)
            row = await real_lock(db, record_id)
            acquired.set()
            await asyncio.wait_for(competitor_started.wait(), timeout=10)
            return row

        path = f"/api/v1/vaccinations/{original['id']}/versions"

        async def correct(key):
            return await self.client.post(
                path,
                json=self.payload() | {"reason": key},
                headers={"Idempotency-Key": key},
            )

        with (
            patch.dict(fixtures.app.dependency_overrides, {get_session: independent_session}),
            patch.object(repository, "lock_vaccination", side_effect=coordinated_lock),
        ):
            first = asyncio.create_task(correct("ml126-concurrent-one"))
            try:
                await asyncio.wait_for(acquired.wait(), timeout=10)
                second = asyncio.create_task(correct("ml126-concurrent-two"))
                try:
                    responses = await asyncio.wait_for(asyncio.gather(first, second), timeout=20)
                finally:
                    if not second.done():
                        second.cancel()
                    await asyncio.gather(second, return_exceptions=True)
            finally:
                if not first.done():
                    first.cancel()
                await asyncio.gather(first, return_exceptions=True)
        self.assertEqual(sorted(r.status_code for r in responses), [201, 409])
        loser = next(r for r in responses if r.status_code == 409)
        self.assertEqual(loser.json()["code"], "STALE_VERSION", loser.text)
        self.assertEqual(await self.state(), (2, 2, 1))
