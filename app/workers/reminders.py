"""Celery Beat schedule and retry-safe in-app reminder jobs."""

import asyncio
from collections.abc import Awaitable, Callable

from celery import Celery
from sqlalchemy.exc import DBAPIError, OperationalError

from app.core.config import settings
from app.database import models as _models  # noqa: F401
from app.database.session import async_session, close_db
from app.modules.medication.occurrence_worker import process_active_schedules
from app.modules.vaccinations.due_worker import drain_due_vaccinations

MAX_RETRIES = 3
RETRY_DELAY_SECONDS = 10
# Celery retains the original expiry on retry. Allow an extra minute for
# execution and queue time in addition to the scheduled retry delays.
TASK_EXPIRY_SECONDS = MAX_RETRIES * RETRY_DELAY_SECONDS + 60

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
            "options": {"expires": TASK_EXPIRY_SECONDS},
        },
        "known-vaccination-dates": {
            "task": "medilink.reminders.process_vaccinations",
            "schedule": 60.0,
            "options": {"expires": TASK_EXPIRY_SECONDS},
        },
    },
)


async def _run_pass(process: Callable[[], Awaitable[None]]) -> None:
    try:
        await process()
    finally:
        # Each task runs its own event loop. Close pooled connections on that loop.
        await close_db()


async def _process_doses() -> None:
    async with async_session.begin() as session:
        await process_active_schedules(session)


async def _process_vaccinations() -> None:
    await drain_due_vaccinations(async_session)


# Limit retries to transient connection/transaction failures. Suppress raw
# database exception details in Celery logs.
def _execute(task, process: Callable[[], Awaitable[None]]) -> None:
    try:
        asyncio.run(_run_pass(process))
    except (DBAPIError, OSError) as error:
        transient = (
            isinstance(error, OSError | OperationalError)
            or error.connection_invalidated
            or getattr(error.orig, "sqlstate", None) in {"40001", "40P01"}
        )
        if transient:
            raise task.retry(countdown=RETRY_DELAY_SECONDS) from None
        raise RuntimeError("Reminder database pass failed.") from None


@app.task(bind=True, name="medilink.reminders.process_doses", max_retries=MAX_RETRIES)
def process_doses(self) -> None:
    _execute(self, _process_doses)


@app.task(bind=True, name="medilink.reminders.process_vaccinations", max_retries=MAX_RETRIES)
def process_vaccinations(self) -> None:
    _execute(self, _process_vaccinations)
