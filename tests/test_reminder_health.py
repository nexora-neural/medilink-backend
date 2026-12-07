from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.database.session import get_session
from app.modules.identity.auth import get_current_user
from app.modules.identity.request_limits import require_authenticated_rate_limit
from app.modules.operations import service
from app.modules.operations.router import router
from app.workers import health, reminders


def test_startup_staleness_failure_and_recovery():
    now = datetime.now(UTC)
    assert health.classify(None, "doses", now)["status"] == "unknown"
    row = SimpleNamespace(status="succeeded", finished_at=now)
    assert health.classify(row, "doses", now)["status"] == "healthy"
    assert health.classify(row, "doses", now + timedelta(seconds=121))["status"] == "stale"
    assert health.classify(row, "vaccinations", now + timedelta(seconds=301))["status"] == "stale"
    row.status = "failed"
    assert health.classify(row, "doses", now)["status"] == "failed"
    row.status = "succeeded"
    assert health.classify(row, "doses", now)["status"] == "healthy"


@pytest.mark.asyncio
async def test_pass_records_failure_and_recovery():
    @asynccontextmanager
    async def begin():
        yield object()

    sessions = SimpleNamespace(begin=begin)
    record = AsyncMock()
    process = AsyncMock(side_effect=[RuntimeError("private"), None])
    with patch.object(reminders, "async_session", sessions), patch.object(
        reminders.health, "record", record
    ), patch.object(reminders, "close_db", AsyncMock()):
        with pytest.raises(RuntimeError):
            await reminders._run_pass(process, "vaccinations")
        await reminders._run_pass(process, "vaccinations")
    assert [call.args[2] for call in record.await_args_list] == [False, True]


@pytest.mark.asyncio
async def test_database_unavailable_does_not_hide_processing_failure():
    @asynccontextmanager
    async def unavailable():
        raise OSError("database unavailable")
        yield

    with patch.object(reminders, "async_session", SimpleNamespace(begin=unavailable)), patch.object(
        reminders, "close_db", AsyncMock()
    ):
        with pytest.raises(RuntimeError, match="processing"):
            await reminders._run_pass(AsyncMock(side_effect=RuntimeError("processing")), "doses")
        with pytest.raises(OSError):
            await reminders._run_pass(AsyncMock(), "doses")


@pytest.mark.asyncio
async def test_status_propagates_database_unavailability():
    session = SimpleNamespace(scalars=AsyncMock(side_effect=OSError("unavailable")))
    with pytest.raises(OSError):
        await health.status(session)


@pytest.mark.asyncio
async def test_openapi_response_contract_matches_endpoint():
    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    app.dependency_overrides[get_session] = lambda: object()
    app.dependency_overrides[get_current_user] = lambda: object()
    app.dependency_overrides[require_authenticated_rate_limit] = lambda: None
    completed = datetime(2026, 1, 1, tzinfo=UTC)
    result = {
        "doses": {"status": "unknown", "last_completed_at": None},
        "vaccinations": {"status": "healthy", "last_completed_at": completed},
    }
    with patch.object(service, "require_admin", AsyncMock()), patch.object(
        health, "status", AsyncMock(return_value=result)
    ):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/api/v1/admin/operations/reminder-health")

    assert response.status_code == 200
    body = response.json()
    schema = app.openapi()
    response_schema = schema["paths"]["/api/v1/admin/operations/reminder-health"]["get"][
        "responses"
    ]["200"]["content"]["application/json"]["schema"]
    schemas = schema["components"]["schemas"]

    def resolve(ref):
        return schemas[ref.rsplit("/", 1)[-1]]

    root = resolve(response_schema["$ref"])
    assert set(root["required"]) == set(root["properties"]) == set(body) == {
        "doses", "vaccinations"
    }
    for kind, item in body.items():
        job = resolve(root["properties"][kind]["$ref"])
        assert set(job["required"]) == set(job["properties"]) == set(item) == {
            "status", "last_completed_at"
        }
        assert set(job["properties"]["status"]["enum"]) == {
            "unknown", "healthy", "failed", "stale"
        }
        assert item["status"] in job["properties"]["status"]["enum"]
        timestamp_types = job["properties"]["last_completed_at"]["anyOf"]
        assert {entry["type"] for entry in timestamp_types} == {"string", "null"}
        assert next(entry for entry in timestamp_types if entry["type"] == "string")["format"] == (
            "date-time"
        )
        if item["last_completed_at"] is not None:
            assert datetime.fromisoformat(item["last_completed_at"]) == completed
    assert body["doses"]["last_completed_at"] is None
