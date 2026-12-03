"""Celery Beat schedule and retry-safe in-app reminder jobs."""

import asyncio
from collections.abc import Awaitable, Callable

from celery import Celery
from sqlalchemy.exc import DBAPIError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.database import models as _models  # noqa: F401
from app.database.session import async_session, close_db
from app.modules.medication.occurrence_worker import process_active_schedules
from app.modules.vaccinations.due_worker import process_due_vaccinations

app = Celery("medilink_reminders", broker=settings.reminder_broker_url)
app.conf.update(
    accept_content=["json"],
    task_default_queue="medilink.reminders",
    task_ignore_result=True,
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    beat_schedule={
        "dose-occurrences": {
            "task": "medilink.reminders.process_doses",
            "schedule": 2.0,
            "options": {"expires": 30},
        },
        "known-vaccination-dates": {
            "task": "medilink.reminders.process_vaccinations",
            "schedule": 60.0,
            "options": {"expires": 90},
        },
    },
)


async def _run_pass(process: Callable[[AsyncSession], Awaitable[int]]) -> None:
    try:
        async with async_session.begin() as session:
            await process(session)
    finally:
        # Each task runs its own event loop. Close pooled connections on that loop.
        await close_db()


# Limit retries to transient connection/transaction failures. Suppress raw
# database exception details in Celery logs.
def _execute(task, process: Callable[[AsyncSession], Awaitable[int]]) -> None:
    try:
        asyncio.run(_run_pass(process))
    except (DBAPIError, OSError) as error:
        transient = (
            isinstance(error, OSError | OperationalError)
            or error.connection_invalidated
            or getattr(error.orig, "sqlstate", None) in {"40001", "40P01"}
        )
        if transient:
            raise task.retry(countdown=10) from None
        raise RuntimeError("Reminder database pass failed.") from None


@app.task(bind=True, name="medilink.reminders.process_doses", max_retries=3)
def process_doses(self) -> None:
    _execute(self, process_active_schedules)


@app.task(bind=True, name="medilink.reminders.process_vaccinations", max_retries=3)
def process_vaccinations(self) -> None:
    _execute(self, process_due_vaccinations)
