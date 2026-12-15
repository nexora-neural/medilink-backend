"""Verify the opt-in UAT calendar fixtures without changing application data."""

from datetime import timedelta

from sqlalchemy import select

from app.database.base import Base
from app.database.seeding.identifiers import seed_id
from app.database.seeding.workflows import calendar_dose_times


async def verify_uat_calendar(connection, profile, patient_uids, reference_date):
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
    schedule_ids = [seed_id(profile.name, "uat-calendar-schedule", s) for s in scenarios]
    dose_ids = [
        seed_id(profile.name, "uat-calendar-dose", f"{s}:{offset}")
        for s in scenarios
        for offset in range(2)
    ]
    vaccine_ids = [
        seed_id(profile.name, "uat-calendar-vaccination", f"{s}:{offset}")
        for s in scenarios
        for offset in range(2)
    ]
    schedule_rows = {
        r.id: r
        for r in (
            await connection.execute(
                select(schedules.c.id, schedules.c.patient_user_id, schedules.c.status).where(
                    schedules.c.id.in_(schedule_ids)
                )
            )
        ).all()
    }
    dose_rows = {
        r.id: r
        for r in (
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
        r.id: r
        for r in (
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
    times = calendar_dose_times(reference_date)
    valid_doses = valid_vaccines = 0
    for index, uid in enumerate(patient_uids):
        patient = patient_ids.get(uid)
        schedule = schedule_rows.get(schedule_ids[index])
        if patient is None or schedule is None or schedule.patient_user_id != patient:
            continue
        if schedule.status != "active":
            continue
        for offset in range(2):
            dose = dose_rows.get(dose_ids[index * 2 + offset])
            if (
                dose
                and dose.schedule_id == schedule.id
                and dose.scheduled_for == times[offset]
                and dose.status != "cancelled"
            ):
                valid_doses += 1
            vaccine = vaccine_rows.get(vaccine_ids[index * 2 + offset])
            if (
                vaccine
                and vaccine.patient_user_id == patient
                and vaccine.status == "active"
                and vaccine.next_dose_on == reference_date + timedelta(days=offset)
            ):
                valid_vaccines += 1
    expected = len(patient_uids) * 2
    return [
        {
            "name": "UAT calendar doses",
            "expected": expected,
            "actual": valid_doses,
            "passed": valid_doses == expected,
        },
        {
            "name": "UAT calendar vaccinations",
            "expected": expected,
            "actual": valid_vaccines,
            "passed": valid_vaccines == expected,
        },
    ]
