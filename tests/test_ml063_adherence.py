"""Adherence API contract and calculation tests."""
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

from pydantic import ValidationError
from app.main import app
from app.modules.medication.enum import DoseResponse
from app.modules.medication.schemas import AdherenceQuery
from app.modules.medication.service import get_adherence


class AdherenceContractTests(TestCase):
    def test_contract_and_query_validation(self):
        operation = app.openapi()["paths"]["/api/v1/patients/{patient_id}/adherence"]["get"]
        self.assertEqual(operation["operationId"], "medilink_077")
        parameters = {p["name"]: p for p in operation["parameters"]}
        self.assertTrue(parameters["from"]["required"])
        self.assertTrue(parameters["to"]["required"])
        for data in (
            {"from": "2026-01-01T00:00:00Z"},
            {"from": "2026-01-02T00:00:00Z", "to": "2026-01-01T00:00:00Z"},
            {"from": "2026-01-01T00:00:00", "to": "2026-01-02T00:00:00Z"},
        ):
            with self.assertRaises(ValidationError):
                AdherenceQuery.model_validate(data)


class AdherenceCalculationTests(IsolatedAsyncioTestCase):
    async def test_counts_and_empty_result(self):
        query = AdherenceQuery.model_validate({"from": "2026-01-01T00:00:00Z", "to": "2026-02-01T00:00:00Z"})
        for rows, expected in [([(DoseResponse.TAKEN, 2), (DoseResponse.SKIPPED, 1), (None, 1)], (2, 1, 1, 4, 50.0)), ([], (0, 0, 0, 0, None))]:
            session = MagicMock()
            session.scalar = AsyncMock(return_value=datetime(2026, 2, 1, tzinfo=UTC))
            session.execute = AsyncMock(return_value=MagicMock(all=MagicMock(return_value=rows)))
            session.commit, session.rollback = AsyncMock(), AsyncMock()
            with patch("app.modules.medication.service.read_access", new_callable=AsyncMock), patch("app.modules.medication.service.append_event", new_callable=AsyncMock):
                result = await get_adherence(session, SimpleNamespace(id=uuid4()), uuid4(), query, "test")
            self.assertEqual((result.taken, result.skipped, result.unreported, result.eligible, result.percentage), expected)
            self.assertEqual(result.label, "Patient-reported adherence")
            session.commit.assert_awaited_once()

    async def test_denied_access_rolls_back(self):
        query = AdherenceQuery.model_validate({"from": "2026-01-01T00:00:00Z", "to": "2026-02-01T00:00:00Z"})
        session = MagicMock()
        session.rollback = AsyncMock()
        session.execute = AsyncMock()
        with patch("app.modules.medication.service.read_access", new_callable=AsyncMock, side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                await get_adherence(session, SimpleNamespace(id=uuid4()), uuid4(), query, "test")
        session.execute.assert_not_awaited()
        session.rollback.assert_awaited_once()
