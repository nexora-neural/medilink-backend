"""In-app notifications for explicitly recorded vaccination due dates."""

from datetime import date
from zoneinfo import ZoneInfo

from sqlalchemy import Text, cast, func, literal, select
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.modules.identity.models import User
from app.modules.notifications.models import Notification
from app.modules.profiles.models import PatientProfile
from app.modules.vaccinations.models import Vaccination, VaccinationStatus

DUE_DATE_ZONE = ZoneInfo("Asia/Colombo")


async def drain_due_vaccinations(
    sessions: async_sessionmaker[AsyncSession], *, batch_size: int = 100
) -> None:
    """Finish the due day selected by the first batch, even across midnight."""
    due_on = None
    while True:
        async with sessions.begin() as session:
            if due_on is None:
                now = await session.scalar(select(func.clock_timestamp()))
                due_on = now.astimezone(DUE_DATE_ZONE).date()
            selected = await process_due_vaccination_batch(
                session, due_on=due_on, batch_size=batch_size
            )
        if selected < batch_size:
            return


async def process_due_vaccination_batch(
    session: AsyncSession, *, due_on: date, batch_size: int = 100
) -> int:
    """Queue a bounded batch in the caller's transaction and return rows selected."""
    due = (
        select(Vaccination.id.label("current_id"), Vaccination.id, Vaccination.supersedes_id)
        .where(
            Vaccination.status == VaccinationStatus.ACTIVE,
            Vaccination.next_dose_on == due_on,
        )
        .cte("due_vaccination_lineage", recursive=True)
    )
    due = due.union_all(
        select(due.c.current_id, Vaccination.id, Vaccination.supersedes_id).join(
            due, Vaccination.id == due.c.supersedes_id
        )
    )
    # The original ID survives corrections. A changed date is a different event.
    dedupe_key = func.concat("vaccination_due:", cast(due.c.id, Text), ":", due_on.isoformat())
    eligible = (
        await session.execute(
            select(Vaccination.id, Vaccination.patient_user_id, dedupe_key)
            .join(due, due.c.current_id == Vaccination.id)
            .join(PatientProfile, PatientProfile.user_id == Vaccination.patient_user_id)
            .join(User, User.id == Vaccination.patient_user_id)
            .where(
                due.c.supersedes_id.is_(None),
                Vaccination.status == VaccinationStatus.ACTIVE,
                Vaccination.next_dose_on == due_on,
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
    for vaccination_id, patient_id, key in eligible:
        profile = await session.get(
            PatientProfile, patient_id, populate_existing=True, with_for_update={"read": True}
        )
        preferences = profile.notification_preferences
        if isinstance(preferences, dict) and preferences.get("vaccination_in_app") is False:
            continue
        await session.execute(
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
        )
    return len(eligible)
