"""Record the result of a restore that an operator has independently checked.

This command records evidence; it does not restore or verify an archive. Run it
only after completing the isolated restore and access checks in the ML-192
runbook.
"""

from __future__ import annotations

import argparse
import asyncio
from uuid import UUID, uuid4

from app.database.session import async_session
from app.modules.operations.service import record_restore_check


async def _record(backup_id: UUID, result: str) -> None:
    async with async_session() as session:
        await record_restore_check(
            session,
            backup_id,
            result,
            request_id=f"restore-check-{uuid4().hex}",
        )


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Record an independently verified database and private-file restore"
    )
    parser.add_argument("--backup-run-id", required=True, type=UUID)
    parser.add_argument("--result", required=True, choices=("passed", "failed"))
    args = parser.parse_args()
    asyncio.run(_record(args.backup_run_id, args.result))
    print(f"Restore check recorded: {args.result}.")


if __name__ == "__main__":
    main()
