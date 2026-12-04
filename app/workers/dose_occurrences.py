"""Run with python -m app.workers.dose_occurrences; Ctrl+C stops polling."""

import asyncio
from uuid import uuid4

from sqlalchemy import select

from app.database import models as _models  # noqa: F401
from app.database.session import async_session
from app.modules.audit.models import AuditEvent
from app.modules.audit.service import append_event
from app.modules.medication.occurrence_worker import process_active_schedules


async def run_once():
    """Commit processing and success evidence together; record failures separately."""
    request_id = f"dose-occurrence-worker:{uuid4()}"
    try:
        async with async_session() as session:
            await process_active_schedules(session, request_id=request_id)
            await session.commit()
    except Exception:
        # The processing session rolls back on exit. Never record exception text.
        try:
            async with async_session() as session:
                already_recorded = await session.scalar(
                    select(AuditEvent.id).where(
                        AuditEvent.action == "dose_occurrence.worker_processed",
                        AuditEvent.request_id == request_id,
                    )
                )
                # A connection can report an error after PostgreSQL committed.
                # If the success event is visible, do not append a contradictory
                # failure event under the same attempt/request ID.
                if already_recorded is None:
                    await append_event(
                        session,
                        action="dose_occurrence.worker_processed",
                        target_type="dose_occurrence_worker",
                        outcome="failed",
                        request_id=request_id,
                        metadata={"code": "WORKER_PASS_FAILED"},
                    )
                    await session.commit()
        except Exception:
            print("Dose-occurrence worker failure evidence could not be saved.", flush=True)
        print("Dose-occurrence worker could not complete a pass; retrying.", flush=True)


async def main():
    while True:
        await run_once()
        await asyncio.sleep(2)


if __name__ == "__main__":
    asyncio.run(main())
