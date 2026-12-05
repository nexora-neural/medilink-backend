"""Celery Beat schedule and retry-safe in-app reminder jobs."""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import date
from functools import partial

from celery import Celery
from sqlalchemy.exc import DBAPIError, OperationalError

from app.core.config import settings
from app.database import models as _models  # noqa: F401
from app.database.session import async_session, close_db
from app.modules.medication.occurrence_worker import process_active_schedules
from app.modules.vaccinations.due_worker import (
    current_vaccination_due_date,
    drain_due_vaccinations,
)
from app.workers import health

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


async def _run_pass(process: Callable[[], Awaitable[None]], kind: str) -> None:
    try:
        try:
            await process()
        except Exception:
            try:
                async with async_session.begin() as session:
                    await health.record(session, kind, False)
            except Exception:
                pass  # An unavailable database is detected by stale evidence.
            raise
        async with async_session.begin() as session:
            await health.record(session, kind, True)
    finally:
        # Each task runs its own event loop. Close pooled connections on that loop.
        await close_db()


async def _process_doses() -> None:
    async with async_session.begin() as session:
        await process_active_schedules(session)


async def _process_vaccinations(retry_kwargs: dict[str, str]) -> None:
    if "due_on" in retry_kwargs:
        due_on = date.fromisoformat(retry_kwargs["due_on"])
    else:
        async with async_session() as session:
            due_on = await current_vaccination_due_date(session)
            retry_kwargs["due_on"] = due_on.isoformat()
    await drain_due_vaccinations(async_session, due_on=due_on)


# Limit retries to transient connection/transaction failures. Suppress raw
# database exception details in Celery logs.
def _execute(
    task,
    process: Callable[[], Awaitable[None]],
    *,
    kind: str,
    retry_kwargs: dict[str, str] | None = None,
) -> None:
    try:
        asyncio.run(_run_pass(process, kind))
    except (DBAPIError, OSError) as error:
        transient = (
            isinstance(error, OSError | OperationalError)
            or error.connection_invalidated
            or getattr(error.orig, "sqlstate", None) in {"40001", "40P01"}
        )
        if transient:
            raise task.retry(countdown=RETRY_DELAY_SECONDS, kwargs=retry_kwargs) from None
        raise RuntimeError("Reminder database pass failed.") from None


@app.task(bind=True, name="medilink.reminders.process_doses", max_retries=MAX_RETRIES)
def process_doses(self) -> None:
    _execute(self, _process_doses, kind="doses")


@app.task(bind=True, name="medilink.reminders.process_vaccinations", max_retries=MAX_RETRIES)
def process_vaccinations(self, due_on: str | None = None) -> None:
    # Celery serializes this date into the retry so a new worker can resume it.
    retry_kwargs = {"due_on": due_on} if due_on is not None else {}
    _execute(
        self,
        partial(_process_vaccinations, retry_kwargs),
        kind="vaccinations",
        retry_kwargs=retry_kwargs,
    )
