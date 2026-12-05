from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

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
