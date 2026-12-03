"""Response and correction audit metadata must pass the real audit validator."""

from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

from pydantic import ValidationError

from app.modules.audit.service import append_event


class ResponseAuditTests(IsolatedAsyncioTestCase):
    async def test_response_and_correction_retain_occurrence_reference(self):
        occurrence_id = str(uuid4())
        for action in ("medication_log.created", "medication_log.corrected"):
            with self.subTest(action=action):
                session = SimpleNamespace(add=Mock(), flush=AsyncMock())
                event = await append_event(
                    session,
                    actor_user_id=uuid4(),
                    action=action,
                    target_type="medication_log",
                    target_id=uuid4(),
                    outcome="success",
                    request_id=str(uuid4()),
                    metadata={"dose_occurrence_id": occurrence_id},
                )
                self.assertEqual(event.metadata_, {"dose_occurrence_id": occurrence_id})
                session.add.assert_called_once_with(event)
                session.flush.assert_awaited_once()

    async def test_response_body_and_correction_reason_are_still_rejected(self):
        for key in ("response", "reported_taken_at", "correction_reason"):
            with self.subTest(key=key):
                session = SimpleNamespace(add=Mock(), flush=AsyncMock())
                with self.assertRaises(ValidationError):
                    await append_event(
                        session,
                        action="medication_log.created",
                        target_type="medication_log",
                        outcome="success",
                        request_id=str(uuid4()),
                        metadata={"dose_occurrence_id": str(uuid4()), key: "private value"},
                    )
                session.add.assert_not_called()
