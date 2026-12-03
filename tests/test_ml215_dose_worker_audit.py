"""Worker pass evidence against a dedicated, migrated PostgreSQL database."""

import os
from contextlib import redirect_stdout
from io import StringIO
from unittest import IsolatedAsyncioTestCase, skipUnless
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.modules.audit.models import AuditEvent
from app.workers import dose_occurrences

URL = os.getenv("ML215_TEST_DATABASE_URL")


class WorkerFailureLoggingTests(IsolatedAsyncioTestCase):
    async def test_audit_store_outage_does_not_expose_error_details(self):
        output = StringIO()
        with (
            patch.object(
                dose_occurrences,
                "process_active_schedules",
                new=AsyncMock(side_effect=RuntimeError("synthetic clinical secret")),
            ),
            patch.object(
                dose_occurrences,
                "append_event",
                new=AsyncMock(side_effect=RuntimeError("synthetic database password")),
            ),
            patch.object(dose_occurrences, "async_session") as session_factory,
            redirect_stdout(output),
        ):
            fake_session = AsyncMock()
            fake_session.scalar.return_value = None
            session_factory.return_value.__aenter__ = AsyncMock(return_value=fake_session)
            session_factory.return_value.__aexit__ = AsyncMock(return_value=False)
            await dose_occurrences.run_once()
        self.assertIn("failure evidence could not be saved", output.getvalue())
        self.assertIn("retrying", output.getvalue())
        self.assertNotIn("synthetic clinical secret", output.getvalue())
        self.assertNotIn("synthetic database password", output.getvalue())


@skipUnless(URL, "Set ML215_TEST_DATABASE_URL to a disposable migrated database")
class WorkerAuditTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine(URL)
        self.addAsyncCleanup(self.engine.dispose)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)

    async def events(self, request_id):
        async with self.sessions() as session:
            return list((await session.scalars(
                select(AuditEvent).where(AuditEvent.request_id == request_id)
            )).all())

    async def test_pass_persists_success_and_result_count(self):
        identifier = uuid4()
        with (
            patch.object(dose_occurrences, "async_session", self.sessions),
            patch.object(dose_occurrences, "uuid4", return_value=identifier),
        ):
            await dose_occurrences.run_once()
        events = await self.events(f"dose-occurrence-worker:{identifier}")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].outcome, "success")
        self.assertIs(type(events[0].metadata_["result_count"]), int)
        self.assertGreaterEqual(events[0].metadata_["result_count"], 0)

    async def test_failed_pass_rolls_back_and_records_sanitized_failure(self):
        identifier = uuid4()

        async def fail(session, **kwargs):
            from app.modules.audit.service import append_event
            await append_event(
                session, action="synthetic.pending", target_type="synthetic",
                outcome="success", request_id=kwargs["request_id"],
            )
            raise RuntimeError("synthetic clinical secret")

        with (
            patch.object(dose_occurrences, "async_session", self.sessions),
            patch.object(dose_occurrences, "uuid4", return_value=identifier),
            patch.object(
                dose_occurrences, "process_active_schedules", new=AsyncMock(side_effect=fail)
            ),
        ):
            await dose_occurrences.run_once()
        events = await self.events(f"dose-occurrence-worker:{identifier}")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].outcome, "failed")
        self.assertEqual(events[0].metadata_, {"code": "WORKER_PASS_FAILED"})
        self.assertNotIn("synthetic clinical secret", str(events[0].metadata_))

    async def test_ambiguous_commit_does_not_append_contradictory_failure(self):
        identifier = uuid4()
        session_count = 0

        def session_factory():
            nonlocal session_count
            session_count += 1
            session = self.sessions()
            if session_count == 1:
                commit = session.commit

                async def commit_then_raise():
                    await commit()
                    raise RuntimeError("synthetic ambiguous connection loss")

                session.commit = commit_then_raise
            return session

        async def record_success(session, *, request_id):
            from app.modules.audit.service import append_event

            await append_event(
                session,
                action="dose_occurrence.worker_processed",
                target_type="dose_occurrence_worker",
                outcome="success",
                request_id=request_id,
                metadata={"result_count": 0},
            )

        with (
            patch.object(dose_occurrences, "async_session", side_effect=session_factory),
            patch.object(dose_occurrences, "uuid4", return_value=identifier),
            patch.object(dose_occurrences, "process_active_schedules", new=record_success),
        ):
            await dose_occurrences.run_once()

        events = await self.events(f"dose-occurrence-worker:{identifier}")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].outcome, "success")
