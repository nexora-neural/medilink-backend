from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest

from app.modules.operations.service import record_restore_check


@pytest.mark.asyncio
@pytest.mark.parametrize("result", ["passed", "failed"])
async def test_record_restore_check_persists_result_and_audit(result):
    backup = SimpleNamespace(
        id=uuid4(),
        status="succeeded",
        database_included=True,
        files_included=True,
        restore_check_status="not_run",
        restore_checked_at=None,
        error_code=None,
    )
    db = SimpleNamespace(scalar=AsyncMock(return_value=backup), commit=AsyncMock())

    with patch(
        "app.modules.operations.service.append_event", new_callable=AsyncMock
    ) as append_event:
        result_row = await record_restore_check(db, backup.id, result, "restore-check-test")

    assert result_row is backup
    assert backup.restore_check_status == result
    assert isinstance(backup.restore_checked_at, datetime)
    assert backup.restore_checked_at.tzinfo == UTC
    assert backup.error_code == ("RESTORE_FAILED" if result == "failed" else None)
    db.commit.assert_awaited_once()
    append_event.assert_awaited_once()
    assert append_event.call_args.kwargs["action"] == "backup.restore_check"
    assert append_event.call_args.kwargs["target_id"] == backup.id
    assert append_event.call_args.kwargs["outcome"] == (
        "success" if result == "passed" else "failed"
    )


@pytest.mark.asyncio
async def test_restore_check_rejects_incomplete_backup_without_writing():
    backup = SimpleNamespace(
        id=uuid4(),
        status="succeeded",
        database_included=True,
        files_included=False,
        restore_check_status="not_run",
        restore_checked_at=None,
        error_code=None,
    )
    db = SimpleNamespace(scalar=AsyncMock(return_value=backup), commit=AsyncMock())

    with patch("app.modules.operations.service.append_event", new_callable=AsyncMock) as audit:
        with pytest.raises(ValueError, match="successful complete backup"):
            await record_restore_check(db, backup.id, "passed", "restore-check-test")

    db.commit.assert_not_awaited()
    audit.assert_not_awaited()
