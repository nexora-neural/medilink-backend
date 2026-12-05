"""Durable, bounded completion evidence for scheduled reminder passes."""

from datetime import datetime, timedelta

from sqlalchemy import DateTime, literal_column, select
from sqlalchemy.dialects.postgresql import insert

from app.modules.audit.models import JobRun

LIMITS = {"doses": timedelta(seconds=120), "vaccinations": timedelta(seconds=300)}
PREFIX = "reminder-health:"
DATABASE_CLOCK = literal_column("clock_timestamp()", type_=DateTime(timezone=True))


async def record(session, kind: str, succeeded: bool) -> None:
    now = DATABASE_CLOCK
    values = dict(
        job_key=PREFIX + kind,
        job_type="reminder_health",
        status="succeeded" if succeeded else "failed",
        attempt_count=1,
        finished_at=now,
        last_error_code=None if succeeded else "JOB_FAILED",
    )
    statement = insert(JobRun).values(**values)
    await session.execute(
        statement.on_conflict_do_update(
            index_elements=[JobRun.job_key],
            set_={
                "status": statement.excluded.status,
                "finished_at": statement.excluded.finished_at,
                "last_error_code": statement.excluded.last_error_code,
            },
            where=JobRun.finished_at <= statement.excluded.finished_at,
        )
    )


def classify(row, kind: str, now: datetime) -> dict:
    if row is None or row.finished_at is None:
        return {"status": "unknown", "last_completed_at": None}
    status = (
        "failed"
        if row.status == "failed"
        else ("stale" if now - row.finished_at > LIMITS[kind] else "healthy")
    )
    return {"status": status, "last_completed_at": row.finished_at}


async def status(session) -> dict:
    rows = (
        await session.scalars(
            select(JobRun).where(JobRun.job_key.in_([PREFIX + kind for kind in LIMITS]))
        )
    ).all()
    by_key = {row.job_key: row for row in rows}
    now = await session.scalar(select(DATABASE_CLOCK))
    return {kind: classify(by_key.get(PREFIX + kind), kind, now) for kind in LIMITS}
