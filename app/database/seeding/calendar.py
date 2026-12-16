"""Verify the opt-in UAT calendar fixtures without changing application data."""

from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select

from app.database.base import Base
from app.database.seeding.calendar_config import DEFAULT_UAT_CALENDAR_DAYS
from app.database.seeding.identifiers import seed_id
from app.database.seeding.workflows import calendar_dose_times

COLOMBO = ZoneInfo("Asia/Colombo")
VACCINATION_FIXTURE_DAYS = 2


async def verify_uat_calendar(
    connection,
    profile,
    patient_uids,
    reference_date,
    calendar_days=DEFAULT_UAT_CALENDAR_DAYS,
):
    tables = Base.metadata.tables
    users = tables["users"]
    schedules = tables["medication_schedules"]
    occurrences = tables["dose_occurrences"]
    vaccinations = tables["vaccinations"]
    patient_ids = dict(
        (
            await connection.execute(
                select(users.c.firebase_uid, users.c.id).where(
                    users.c.firebase_uid.in_(patient_uids)
                )
            )
        ).all()
    )
    scenarios = [f"{profile.name}:{i:04d}" for i in range(len(patient_uids))]
    schedule_ids = [
        seed_id(profile.name, "uat-calendar-schedule", scenario) for scenario in scenarios
    ]
    dose_ids = [
        seed_id(profile.name, "uat-calendar-dose", f"{scenario}:{offset}")
        for scenario in scenarios
        for offset in range(calendar_days)
    ]
    vaccine_ids = [
        seed_id(profile.name, "uat-calendar-vaccination", f"{scenario}:{offset}")
        for scenario in scenarios
        for offset in range(VACCINATION_FIXTURE_DAYS)
    ]
    schedule_rows = {
        row.id: row
        for row in (
            await connection.execute(
                select(
                    schedules.c.id,
                    schedules.c.patient_user_id,
                    schedules.c.status,
                    schedules.c.ends_at,
                ).where(schedules.c.id.in_(schedule_ids))
            )
        ).all()
    }
    dose_rows = {
        row.id: row
        for row in (
            await connection.execute(
                select(
                    occurrences.c.id,
                    occurrences.c.schedule_id,
                    occurrences.c.scheduled_for,
                    occurrences.c.status,
                ).where(occurrences.c.id.in_(dose_ids))
            )
        ).all()
    }
    vaccine_rows = {
        row.id: row
        for row in (
            await connection.execute(
                select(
                    vaccinations.c.id,
                    vaccinations.c.patient_user_id,
                    vaccinations.c.next_dose_on,
                    vaccinations.c.status,
                ).where(vaccinations.c.id.in_(vaccine_ids))
            )
        ).all()
    }
    times = calendar_dose_times(reference_date, calendar_days)
    expected_end = datetime.combine(
        reference_date + timedelta(days=calendar_days), time.min, tzinfo=COLOMBO
    ).astimezone(UTC)
    valid_doses = valid_vaccines = 0
    for index, uid in enumerate(patient_uids):
        patient = patient_ids.get(uid)
        schedule = schedule_rows.get(schedule_ids[index])
        if (
            patient is None
            or schedule is None
            or schedule.patient_user_id != patient
            or schedule.status != "active"
            or schedule.ends_at != expected_end
        ):
            continue
        for offset in range(calendar_days):
            dose = dose_rows.get(dose_ids[index * calendar_days + offset])
            if (
                dose
                and dose.schedule_id == schedule.id
                and dose.scheduled_for == times[offset]
                and dose.status != "cancelled"
            ):
                valid_doses += 1
        for offset in range(VACCINATION_FIXTURE_DAYS):
            vaccine = vaccine_rows.get(vaccine_ids[index * VACCINATION_FIXTURE_DAYS + offset])
            if (
                vaccine
                and vaccine.patient_user_id == patient
                and vaccine.status == "active"
                and vaccine.next_dose_on == reference_date + timedelta(days=offset)
            ):
                valid_vaccines += 1
    expected_doses = len(patient_uids) * calendar_days
    expected_vaccinations = len(patient_uids) * VACCINATION_FIXTURE_DAYS
    return [
        {
            "name": "UAT calendar doses",
            "expected": expected_doses,
            "actual": valid_doses,
            "passed": valid_doses == expected_doses,
        },
        {
            "name": "UAT calendar vaccinations",
            "expected": expected_vaccinations,
            "actual": valid_vaccines,
            "passed": valid_vaccines == expected_vaccinations,
        },
    ]
