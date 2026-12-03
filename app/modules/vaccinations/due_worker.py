"""In-app notifications for explicitly recorded vaccination due dates."""

from datetime import datetime
from zoneinfo import ZoneInfo

from sqlalchemy import Text, cast, func, literal, select
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.identity.models import User
from app.modules.notifications.models import Notification
from app.modules.profiles.models import PatientProfile
from app.modules.vaccinations.models import Vaccination, VaccinationStatus

DUE_DATE_ZONE = ZoneInfo("Asia/Colombo")


async def process_due_vaccinations(
    session: AsyncSession, *, now: datetime | None = None, batch_size: int = 100
) -> int:
    """Queue today's known due dates in the caller's transaction."""
    if now is None:
        now = await session.scalar(select(func.clock_timestamp()))
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    today = now.astimezone(DUE_DATE_ZONE).date()
    due = (
        select(Vaccination.id.label("current_id"), Vaccination.id, Vaccination.supersedes_id)
        .where(
            Vaccination.status == VaccinationStatus.ACTIVE,
            Vaccination.next_dose_on == today,
        )
        .cte("due_vaccination_lineage", recursive=True)
    )
    due = due.union_all(
        select(due.c.current_id, Vaccination.id, Vaccination.supersedes_id).join(
            due, Vaccination.id == due.c.supersedes_id
        )
    )
    # The original ID survives corrections. A changed date is a different event.
    dedupe_key = func.concat("vaccination_due:", cast(due.c.id, Text), ":", today.isoformat())
    eligible = (
        await session.execute(
            select(Vaccination.id, Vaccination.patient_user_id, dedupe_key)
            .join(due, due.c.current_id == Vaccination.id)
            .join(PatientProfile, PatientProfile.user_id == Vaccination.patient_user_id)
            .join(User, User.id == Vaccination.patient_user_id)
            .where(
                due.c.supersedes_id.is_(None),
                Vaccination.status == VaccinationStatus.ACTIVE,
                Vaccination.next_dose_on == today,
                User.status == "active",
                PatientProfile.notification_preferences["vaccination_in_app"].is_distinct_from(
                    cast(literal("false"), JSONB)
                ),
                ~select(Notification.id).where(Notification.dedupe_key == dedupe_key).exists(),
            )
            .order_by(Vaccination.id)
            .limit(batch_size)
            .with_for_update(of=Vaccination, skip_locked=True)
        )
    ).all()
    delivered = 0
    for vaccination_id, patient_id, key in eligible:
        profile = await session.get(
            PatientProfile, patient_id, populate_existing=True, with_for_update={"read": True}
        )
        preferences = profile.notification_preferences
        if isinstance(preferences, dict) and preferences.get("vaccination_in_app") is False:
            continue
        result = await session.execute(
            insert(Notification)
            .values(
                user_id=patient_id,
                notification_type="vaccination_due",
                title="Vaccination reminder",
                body="A recorded vaccine dose is due today.",
                related_type="vaccination",
                related_id=vaccination_id,
                dedupe_key=key,
            )
            .on_conflict_do_nothing(index_elements=[Notification.dedupe_key])
            .returning(Notification.id)
        )
        delivered += int(result.scalar_one_or_none() is not None)
    return delivered
