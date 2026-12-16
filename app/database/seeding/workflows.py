"""Additional contract-valid rows that scale the existing connected demo journey."""

import hashlib
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import select

from app.database.base import Base
from app.database.seed_synthetic_journeys import demo_id, global_demo_id
from app.database.seeding.calendar_config import DEFAULT_UAT_CALENDAR_DAYS
from app.database.seeding.identifiers import seed_id
from app.database.seeding.profiles import SeedProfile
from app.database.seeding.test_accounts import enabled

COLOMBO = ZoneInfo("Asia/Colombo")
GRANT_CATEGORIES = (
    "history_allergies",
    "prescriptions",
    "reports",
    "measurements_vaccinations",
    "medication_logs",
)


async def _insert(connection, table_name: str, values: dict, key: tuple[str, ...], tracker=None):
    table = Base.metadata.tables[table_name]
    identity = {field: values[field] for field in key}
    row = (await connection.execute(select(table).filter_by(**identity))).mappings().one_or_none()
    if row is not None:
        for field, value in values.items():
            if field in key or field.endswith("_id"):
                if row[field] != value:
                    raise RuntimeError(f"Synthetic {table_name} identity collision")
        if tracker is not None:
            tracker.record_existing()
        return False
    await connection.execute(table.insert().values(**values))
    if tracker is not None:
        await tracker.record_insert(connection, table_name, identity)
    return True


async def seed_catalogue(connection, profile: SeedProfile, tracker=None) -> list:
    """Create the profile's deterministic sample medicine catalogue."""
    table = Base.metadata.tables["medicines"]
    base_count = profile.patient_count * 2
    ids = []
    for index in range(max(0, profile.medicine_count - base_count)):
        medicine_id = seed_id(profile.name, "medicine", f"{index:04d}")
        ids.append(medicine_id)
        await _insert(
            connection,
            "medicines",
            {
                "id": medicine_id,
                "generic_name": f"Synthetic sample medicine {index + 1:04d}",
                "brand_name": f"Fictional brand {index + 1:04d}",
                "strength": f"{25 + (index % 10) * 25} mg",
                "form": ("tablet", "capsule", "liquid", "cream")[index % 4],
                "is_sample": True,
            },
            ("id",),
            tracker,
        )
    existing = (
        (await connection.execute(select(table.c.id).where(table.c.id.in_(ids)))).scalars().all()
        if ids
        else []
    )
    if len(existing) != len(ids):
        raise RuntimeError("Synthetic medicine catalogue is incomplete")
    return ids


async def _user_id(connection, firebase_uid: str):
    table = Base.metadata.tables["users"]
    identifier = await connection.scalar(
        select(table.c.id).where(table.c.firebase_uid == firebase_uid)
    )
    if identifier is None:
        raise RuntimeError("Synthetic workflow account was not seeded")
    return identifier


async def _seed_grants_and_consultations(
    connection, profile, scenario, patient_id, doctor_id, reference, tracker
):
    ids = []
    for index in range(profile.extra_consultations_per_patient):
        grant_id = seed_id(profile.name, "access-grant", f"{scenario}:{index:02d}")
        consultation_id = seed_id(profile.name, "consultation", f"{scenario}:{index:02d}")
        ids.append((grant_id, consultation_id))
        started = reference - timedelta(days=12 + index * 5)
        revoked = index == 1
        expired = index == 0
        await _insert(
            connection,
            "access_grants",
            {
                "id": grant_id,
                "patient_user_id": patient_id,
                "professional_user_id": doctor_id,
                "organization_id": demo_id("doctor-clinic", scenario=scenario),
                "allow_consultation": index == 0,
                "status": "revoked" if revoked else "expired" if expired else "active",
                "starts_at": started - timedelta(days=3),
                "expires_at": started + timedelta(days=5 if expired else 180),
                "revoked_at": reference - timedelta(days=2) if revoked else None,
                "revocation_reason": "Synthetic consent withdrawal" if revoked else None,
            },
            ("id",),
            tracker,
        )
        categories = GRANT_CATEGORIES if index == 0 else ("history_allergies",)
        for category in categories:
            await _insert(
                connection,
                "grant_categories",
                {"grant_id": grant_id, "category": category},
                ("grant_id", "category"),
                tracker,
            )
        await _insert(
            connection,
            "consultations",
            {
                "id": consultation_id,
                "patient_user_id": patient_id,
                "doctor_user_id": doctor_id,
                "organization_id": demo_id("doctor-clinic", scenario=scenario),
                "grant_id": grant_id,
                "started_at": started,
                "ended_at": started + timedelta(minutes=25),
                "summary": "Synthetic QA consultation record",
            },
            ("id",),
            tracker,
        )
    return ids


async def _seed_prescriptions(
    connection,
    profile,
    scenario,
    patient_id,
    doctor_id,
    consultation_id,
    medicine_ids,
    reference,
    tracker,
):
    if not medicine_ids:
        raise RuntimeError("Synthetic medicine catalogue is empty")
    extra_rx_ids = []
    items_by_rx = []
    for rx_index in range(profile.extra_prescriptions_per_patient):
        prescription_id = seed_id(profile.name, "prescription", f"{scenario}:extra:{rx_index:02d}")
        extra_rx_ids.append(prescription_id)
        issued_at = reference - timedelta(days=8 + rx_index * 13)
        await _insert(
            connection,
            "prescriptions",
            {
                "id": prescription_id,
                "patient_user_id": patient_id,
                "consultation_id": consultation_id,
                "prescriber_user_id": doctor_id,
                "source": "doctor",
                "review_status": "not_applicable",
                "status": "active",
                "issued_at": issued_at,
                "starts_on": issued_at.date(),
                "created_by": doctor_id,
                "created_at": issued_at,
                "updated_at": issued_at,
            },
            ("id",),
            tracker,
        )
        items = []
        for item_index in range(4):
            global_index = (
                int(scenario[-4:]) * profile.extra_prescriptions_per_patient * 4
                + rx_index * 4
                + item_index
            ) % len(medicine_ids)
            medicine_id = medicine_ids[global_index]
            item_id = seed_id(
                profile.name,
                "prescription-item",
                f"{scenario}:extra:{rx_index:02d}:{item_index:02d}",
            )
            items.append(item_id)
            await _insert(
                connection,
                "prescription_items",
                {
                    "id": item_id,
                    "prescription_id": prescription_id,
                    "medicine_id": medicine_id,
                    "medicine_name_snapshot": f"Synthetic sample medicine {global_index + 1:04d}",
                    "dose_text": "One sample dose",
                    "route": "oral",
                    "frequency": "daily",
                    "duration_days": 14,
                    "instructions": "Fictional test data. Not for clinical use.",
                    "quantity": Decimal("14"),
                    "quantity_unit": "tablet",
                    "suggested_reminder_times": [time(8, 0)],
                },
                ("id",),
                tracker,
            )
        items_by_rx.append(items)
    return extra_rx_ids, items_by_rx


async def _seed_schedules_and_doses(
    connection, profile, scenario, patient_id, extra_rx_ids, items_by_rx, reference, tracker
):
    base_schedule = demo_id("schedule", scenario=scenario)
    schedule_ids = [base_schedule]
    for index in range(min(2, len(extra_rx_ids))):
        schedule_id = seed_id(profile.name, "medication-schedule", f"{scenario}:{index:02d}")
        schedule_ids.append(schedule_id)
        starts = reference - timedelta(days=90)
        await _insert(
            connection,
            "medication_schedules",
            {
                "id": schedule_id,
                "prescription_item_id": items_by_rx[index][0],
                "patient_user_id": patient_id,
                "timezone": "Asia/Colombo",
                "starts_at": starts,
                "confirmed_at": starts,
                "status": "active",
                "occurrences_generated_through": reference,
            },
            ("id",),
            tracker,
        )
        await _insert(
            connection,
            "schedule_times",
            {
                "id": seed_id(profile.name, "schedule-time", f"{scenario}:{index:02d}"),
                "schedule_id": schedule_id,
                "time_of_day": time(8, 0),
            },
            ("id",),
            tracker,
        )

    log_count = profile.extra_logs_per_patient
    for index in range(profile.extra_occurrences_per_patient):
        schedule_id = schedule_ids[1 + index % max(1, len(schedule_ids) - 1)]
        answered = index < log_count
        if answered:
            status = "taken" if index % 2 == 0 else "skipped"
        else:
            status = ("unreported", "due", "upcoming")[(index - log_count) % 3]
        if status == "upcoming":
            local_day = reference.astimezone(COLOMBO).date() + timedelta(days=1 + index)
        else:
            local_day = reference.astimezone(COLOMBO).date() - timedelta(days=35 + index)
        local_at = datetime.combine(local_day, time(8, 0), tzinfo=COLOMBO)
        scheduled_for = local_at.astimezone(UTC)
        occurrence_id = seed_id(profile.name, "dose-occurrence", f"{scenario}:{index:04d}")
        await _insert(
            connection,
            "dose_occurrences",
            {
                "id": occurrence_id,
                "schedule_id": schedule_id,
                "scheduled_for": scheduled_for,
                "status": status,
            },
            ("id",),
            tracker,
        )
        if answered:
            await _insert(
                connection,
                "medication_logs",
                {
                    "id": seed_id(profile.name, "medication-log", f"{scenario}:{index:04d}"),
                    "dose_occurrence_id": occurrence_id,
                    "response": status,
                    "reported_taken_at": scheduled_for + timedelta(minutes=10)
                    if status == "taken"
                    else None,
                    "recorded_by": patient_id,
                    "recorded_at": scheduled_for + timedelta(minutes=15),
                },
                ("id",),
                tracker,
            )
    return schedule_ids


def calendar_dose_times(reference_date, days=DEFAULT_UAT_CALENDAR_DAYS):
    """Return one local 08:00 medication occurrence time per calendar day."""
    return [
        datetime.combine(
            reference_date + timedelta(days=offset), time(8), tzinfo=COLOMBO
        ).astimezone(UTC)
        for offset in range(days)
    ]


def calendar_dose_status(instant, reference_date, now):
    """Use the current local clock for today's seed and a fixed snapshot for other dates."""
    local_today = now.astimezone(COLOMBO).date()
    as_of = (
        now
        if reference_date == local_today
        else datetime.combine(reference_date, time(12), tzinfo=UTC)
    )
    return "upcoming" if instant > as_of else "due" if instant == as_of else "unreported"


async def seed_uat_calendar(
    connection,
    profile,
    scenario,
    patient_id,
    item_id,
    reference_date,
    tracker,
    calendar_days=DEFAULT_UAT_CALENDAR_DAYS,
):
    """Add a daily medication schedule and two vaccination examples to a UAT profile."""
    schedule_id = seed_id(profile.name, "uat-calendar-schedule", scenario)
    starts = datetime.combine(reference_date, time.min, tzinfo=COLOMBO).astimezone(UTC)
    doses = calendar_dose_times(reference_date, calendar_days)
    await _insert(
        connection,
        "medication_schedules",
        {
            "id": schedule_id,
            "prescription_item_id": item_id,
            "patient_user_id": patient_id,
            "timezone": "Asia/Colombo",
            "starts_at": starts,
            "confirmed_at": starts,
            "ends_at": datetime.combine(
                reference_date + timedelta(days=calendar_days), time.min, tzinfo=COLOMBO
            ).astimezone(UTC),
            "status": "active",
            "occurrences_generated_through": doses[-1],
        },
        ("id",),
        tracker,
    )
    await _insert(
        connection,
        "schedule_times",
        {
            "id": seed_id(profile.name, "uat-calendar-time", scenario),
            "schedule_id": schedule_id,
            "time_of_day": time(8),
        },
        ("id",),
        tracker,
    )
    for offset, instant in enumerate(doses):
        await _insert(
            connection,
            "dose_occurrences",
            {
                "id": seed_id(profile.name, "uat-calendar-dose", f"{scenario}:{offset}"),
                "schedule_id": schedule_id,
                "scheduled_for": instant,
                "status": calendar_dose_status(instant, reference_date, datetime.now(UTC)),
            },
            ("id",),
            tracker,
        )
    for offset in range(2):
        await _insert(
            connection,
            "vaccinations",
            {
                "id": seed_id(profile.name, "uat-calendar-vaccination", f"{scenario}:{offset}"),
                "patient_user_id": patient_id,
                "vaccine_name": f"Synthetic UAT vaccine {offset + 1}",
                "administered_on": reference_date - timedelta(days=365),
                "next_dose_on": reference_date + timedelta(days=offset),
                "recorded_by": patient_id,
                "source": "patient",
                "notes": "Synthetic UAT calendar fixture; not clinical guidance.",
            },
            ("id",),
            tracker,
        )


async def _seed_reports(connection, profile, scenario, patient_id, reference, tracker):
    tables = Base.metadata.tables
    users = tables["users"]
    user_roles = tables["user_roles"]
    roles = tables["roles"]
    professionals = tables["professional_profiles"]
    memberships = tables["organization_memberships"]
    organizations = tables["organizations"]
    lab_identity = (
        await connection.execute(
            select(users.c.id.label("user_id"), organizations.c.id.label("laboratory_id"))
            .join(user_roles, user_roles.c.user_id == users.c.id)
            .join(roles, roles.c.id == user_roles.c.role_id)
            .join(professionals, professionals.c.user_id == users.c.id)
            .join(memberships, memberships.c.user_id == users.c.id)
            .join(organizations, organizations.c.id == memberships.c.organization_id)
            .where(
                users.c.status == "active",
                user_roles.c.revoked_at.is_(None),
                roles.c.code == "lab_staff",
                professionals.c.role == "lab_staff",
                professionals.c.verification_status == "approved",
                memberships.c.role == "lab_staff",
                memberships.c.status == "approved",
                organizations.c.type == "laboratory",
                organizations.c.status == "active",
            )
            .order_by(users.c.id, organizations.c.id)
            .offset(int(scenario[-4:]) % 2 if enabled() else 0)
            .limit(1)
        )
    ).one_or_none()
    if lab_identity is None:
        raise RuntimeError(
            "A verified synthetic lab staff member and active laboratory are required"
        )
    lab_staff_id, laboratory_id = lab_identity
    report_ids = []
    for index in range(profile.extra_reports_per_patient):
        document_id = seed_id(profile.name, "document", f"{scenario}:report:{index:02d}")
        report_id = seed_id(profile.name, "report", f"{scenario}:report:{index:02d}")
        request_id = seed_id(profile.name, "lab-upload-request", f"{scenario}:report:{index:02d}")
        identity_id = seed_id(profile.name, "report-identity", f"{scenario}:{index:02d}")
        report_ids.append(report_id)
        created_at = reference - timedelta(days=90 - 30 * index)
        await _insert(
            connection,
            "lab_upload_requests",
            {
                "id": request_id,
                "patient_user_id": patient_id,
                "laboratory_id": laboratory_id,
                "request_token_hash": hashlib.sha256(
                    f"synthetic-seed:{profile.name}:{scenario}:report:{index:02d}".encode()
                ).hexdigest(),
                "expires_at": created_at + timedelta(days=7),
                "status": "used",
                "created_at": created_at,
                "used_at": created_at + timedelta(hours=1),
            },
            ("id",),
            tracker,
        )
        await _insert(
            connection,
            "report_identities",
            {
                "id": identity_id,
                "patient_user_id": patient_id,
                "laboratory_id": laboratory_id,
                "lab_reference": f"SEED-{profile.name.upper()}-{scenario.upper()}-{index + 1:02d}",
                "initial_upload_request_id": request_id,
                "created_at": created_at + timedelta(hours=1),
            },
            ("id",),
            tracker,
        )
        if index == 0:
            for suffix, status, created_offset, expiry_offset, reason in (
                ("expired", "expired", 10, 1, None),
                ("revoked", "revoked", 3, -4, "Synthetic QA revocation example"),
            ):
                request_created_at = reference - timedelta(days=created_offset)
                await _insert(
                    connection,
                    "lab_upload_requests",
                    {
                        "id": seed_id(profile.name, "lab-upload-request", f"{scenario}:{suffix}"),
                        "patient_user_id": patient_id,
                        "laboratory_id": laboratory_id,
                        "request_token_hash": hashlib.sha256(
                            f"synthetic-seed:{profile.name}:{scenario}:{suffix}".encode()
                        ).hexdigest(),
                        "expires_at": reference - timedelta(days=expiry_offset),
                        "status": status,
                        "created_at": request_created_at,
                        "used_at": None,
                        "revocation_reason": reason,
                    },
                    ("id",),
                    tracker,
                )
        from app.database.seeding.assets import make_asset

        asset = make_asset(profile.name, f"{scenario}:report:{index:02d}", "report")
        await _insert(
            connection,
            "documents",
            {
                "id": document_id,
                "owner_user_id": patient_id,
                "patient_user_id": patient_id,
                "uploaded_by": lab_staff_id,
                "source": "lab_staff",
                "document_type": "report",
                "original_filename": asset.filename,
                "storage_key": document_id.hex,
                "media_type": asset.media_type,
                "byte_size": len(asset.content),
                "sha256": hashlib.sha256(asset.content).hexdigest(),
                "status": "superseded" if index == 0 else "active",
                "supersedes_id": None
                if index == 0
                else seed_id(profile.name, "document", f"{scenario}:report:00"),
            },
            ("id",),
            tracker,
        )
        await _insert(
            connection,
            "reports",
            {
                "id": report_id,
                "patient_user_id": patient_id,
                "document_id": document_id,
                "report_type": ("Synthetic blood panel", "Synthetic corrected report")[index],
                "report_date": reference.date() - timedelta(days=90 - 30 * index),
                "notes": "Fictional report fixture for local pagination and history checks.",
                "source": "lab_staff",
                "uploaded_by": lab_staff_id,
                "laboratory_id": laboratory_id,
                "report_identity_id": identity_id,
                "upload_request_id": request_id,
                "status": "superseded" if index == 0 else "active",
                "created_at": created_at + timedelta(hours=1),
                "supersedes_id": None if index == 0 else report_ids[0],
                "correction_reason": None if index == 0 else "Synthetic QA correction example",
            },
            ("id",),
            tracker,
        )
    return report_ids


async def _seed_measurements_and_vaccinations(
    connection, profile, scenario, patient_id, reference, tracker
):
    for index in range(profile.extra_measurements_per_patient):
        measurement_type = ("weight", "blood_glucose", "blood_pressure")[index % 3]
        if measurement_type == "weight":
            value, secondary, unit = Decimal("68.0") + Decimal(index % 7), None, "kg"
        elif measurement_type == "blood_glucose":
            value, secondary, unit = Decimal("4.8") + Decimal(index % 5) / 10, None, "mmol/L"
        else:
            value, secondary, unit = Decimal("118") + Decimal(index % 8), Decimal("76"), "mmHg"
        await _insert(
            connection,
            "measurements",
            {
                "id": seed_id(profile.name, "measurement", f"{scenario}:{index:03d}"),
                "patient_user_id": patient_id,
                "type": measurement_type,
                "value": value,
                "secondary_value": secondary,
                "unit": unit,
                "measured_at": reference - timedelta(days=7 * (1 + index)),
                "recorded_by": patient_id,
                "source": "patient",
                "notes": "Synthetic sample measurement; not clinical guidance.",
            },
            ("id",),
            tracker,
        )
    vaccine_ids = []
    for index in range(profile.extra_vaccinations_per_patient):
        vaccination_id = seed_id(profile.name, "vaccination", f"{scenario}:{index:02d}")
        vaccine_ids.append(vaccination_id)
        administered = reference.date() - timedelta(days=365 - index * 120)
        await _insert(
            connection,
            "vaccinations",
            {
                "id": vaccination_id,
                "patient_user_id": patient_id,
                "vaccine_name": f"Synthetic vaccine history {index + 1}",
                "administered_on": administered,
                "next_dose_on": (
                    reference.date() if index == 0 else reference.date() + timedelta(days=90)
                ),
                "dose_details": "Fictional test entry",
                "recorded_by": patient_id,
                "source": "patient",
                "notes": "Synthetic QA fixture; not a clinical recommendation.",
            },
            ("id",),
            tracker,
        )
    return vaccine_ids


async def _seed_retry_ocr_jobs(connection, profile, scenario, patient_id, tracker):
    if not profile.extra_ocr_jobs_per_patient:
        return
    from app.database.seeding.assets import make_asset

    for index in range(profile.extra_ocr_jobs_per_patient):
        asset_scenario = f"{scenario}:retry:{index:04d}"
        document_id = seed_id(profile.name, "document", f"{scenario}:ocr-retry:{index:04d}")
        asset = make_asset(profile.name, asset_scenario, "prescription")
        await _insert(
            connection,
            "documents",
            {
                "id": document_id,
                "owner_user_id": patient_id,
                "patient_user_id": patient_id,
                "uploaded_by": patient_id,
                "source": "patient",
                "document_type": "prescription",
                "original_filename": asset.filename,
                "storage_key": document_id.hex,
                "media_type": asset.media_type,
                "byte_size": len(asset.content),
                "sha256": hashlib.sha256(asset.content).hexdigest(),
            },
            ("id",),
            tracker,
        )
        await _insert(
            connection,
            "prescription_ocr_jobs",
            {
                "id": seed_id(profile.name, "ocr-job", f"{scenario}:retry:{index:04d}"),
                "patient_user_id": patient_id,
                "original_document_id": document_id,
                "requested_by_user_id": patient_id,
                "status": "failed",
                "attempt_count": 2,
                "error_code": "SYNTHETIC_OCR_RETRY_FAILURE",
            },
            ("id",),
            tracker,
        )


async def _seed_history(
    connection, profile, scenario, patient_id, doctor_id, consultation_id, reference, tracker
):
    count = max(0, profile.clinical_history_count - profile.patient_count * 4)
    for index in range(count // profile.patient_count):
        record_kind = ("conditions", "diagnoses", "allergies", "clinical_notes")[index % 4]
        field, value = {
            "conditions": ("condition_name", "Synthetic condition history"),
            "diagnoses": ("diagnosis_name", "Synthetic diagnosis history"),
            "allergies": ("allergen", "Synthetic test allergen"),
            "clinical_notes": ("note_text", "Synthetic clinical history note."),
        }[record_kind]
        values = {
            "id": seed_id(profile.name, "clinical-history", f"{scenario}:{index:02d}"),
            "patient_user_id": patient_id,
            "consultation_id": consultation_id,
            "recorded_by": doctor_id,
            "source": "doctor",
            field: value,
        }
        if record_kind == "conditions":
            values["recorded_at"] = reference - timedelta(days=20)
        elif record_kind == "diagnoses":
            values["diagnosed_at"] = reference - timedelta(days=18)
        elif record_kind == "allergies":
            values["recorded_at"] = reference - timedelta(days=17)
        else:
            values["note_type"] = "consultation"
            values["recorded_at"] = reference - timedelta(days=16)
        await _insert(connection, record_kind, values, ("id",), tracker)


async def _seed_templates(connection, profile, scenario, doctor_id, medicine_ids, tracker):
    for index in range(profile.extra_templates_per_patient):
        template_id = seed_id(profile.name, "prescription-template", f"{scenario}:{index:02d}")
        template_item_id = seed_id(
            profile.name, "prescription-template-item", f"{scenario}:{index:02d}"
        )
        medicine_id = medicine_ids[(int(scenario[-4:]) + index) % len(medicine_ids)]
        await _insert(
            connection,
            "prescription_templates",
            {
                "id": template_id,
                "doctor_user_id": doctor_id,
                "name": f"Synthetic {profile.name.title()} template {scenario[-4:]}-{index + 1}",
                "template_type": "template",
            },
            ("id",),
            tracker,
        )
        await _insert(
            connection,
            "prescription_template_items",
            {
                "id": template_item_id,
                "template_id": template_id,
                "position": 1,
                "medicine_id": medicine_id,
                "medicine_name_snapshot": "Fictional sample medicine",
                "dose_text": "One sample dose",
                "frequency": "daily",
            },
            ("id",),
            tracker,
        )


async def _seed_dispensing(connection, profile, scenario, reference, tracker):
    prescription_id = demo_id("prescription", scenario=scenario)
    item_id = demo_id("item", scenario=scenario)
    event_id = seed_id(profile.name, "dispensing-event", scenario)
    alternate = enabled() and int(scenario[-4:]) % 2 == 1
    pharmacist_id = (
        seed_id(profile.name, "user", "pharmacist:003")
        if alternate
        else global_demo_id("pharmacist")
    )
    pharmacy_id = (
        seed_id(profile.name, "test-organization", "pharmacy")
        if alternate
        else global_demo_id("pharmacy")
    )
    await _insert(
        connection,
        "dispensing_events",
        {
            "id": event_id,
            "prescription_id": prescription_id,
            "pharmacist_user_id": pharmacist_id,
            "organization_id": pharmacy_id,
            "dispensed_at": reference - timedelta(days=1),
            "request_key": f"seed:{profile.name}:{scenario}:dispense",
            "notes": "Synthetic local dispensing history fixture; workflow not executed.",
        },
        ("id",),
        tracker,
    )
    await _insert(
        connection,
        "dispensing_items",
        {
            "id": seed_id(profile.name, "dispensing-item", scenario),
            "event_id": event_id,
            "prescription_item_id": item_id,
            "quantity": Decimal("2"),
            "quantity_unit": "tablet",
        },
        ("id",),
        tracker,
    )


async def _seed_notifications(
    connection, profile, scenario, patient_id, report_ids, vaccine_ids, reference, tracker
):
    # Worker-compatible dedupe keys make a later worker run safe and idempotent.
    notifications = []
    for report_id in report_ids:
        notifications.append(
            (
                "report_accepted",
                "Report available",
                "A synthetic report has been added to test data.",
                "report",
                report_id,
                f"report_accepted:{report_id}",
            )
        )
    if vaccine_ids:
        due_on = reference.date()
        notifications.append(
            (
                "vaccination_due",
                "Vaccination reminder",
                "A synthetic vaccine dose is due.",
                "vaccination",
                vaccine_ids[0],
                f"vaccination_due:{vaccine_ids[0]}:{due_on.isoformat()}",
            )
        )
    needed_reminders = profile.notifications_per_patient - len(notifications)
    reminder_occurrences = [demo_id("dose-unreported", scenario=scenario)]
    for occurrence_index in range(
        profile.extra_logs_per_patient, profile.extra_occurrences_per_patient
    ):
        if (occurrence_index - profile.extra_logs_per_patient) % 3 == 2:
            continue
        reminder_occurrences.append(
            seed_id(profile.name, "dose-occurrence", f"{scenario}:{occurrence_index:04d}")
        )
        if len(reminder_occurrences) >= needed_reminders:
            break
    if len(reminder_occurrences) < needed_reminders:
        raise RuntimeError("Not enough due synthetic dose occurrences for notification fixtures")
    for occurrence_id in reminder_occurrences[:needed_reminders]:
        notifications.append(
            (
                "dose_reminder",
                "Medication reminder",
                "A synthetic scheduled dose is included for local testing.",
                "dose_occurrence",
                occurrence_id,
                f"dose_reminder:{occurrence_id}:scheduled",
            )
        )
    for index, (kind, title, body, related_type, related_id, dedupe_key) in enumerate(
        notifications
    ):
        await _insert(
            connection,
            "notifications",
            {
                "id": seed_id(profile.name, "notification", f"{scenario}:{index:02d}"),
                "user_id": patient_id,
                "notification_type": kind,
                "title": title,
                "body": body,
                "related_type": related_type,
                "related_id": related_id,
                "created_at": reference - timedelta(days=index),
                "read_at": None if index % 2 else reference - timedelta(hours=1),
                "dedupe_key": dedupe_key,
            },
            ("id",),
            tracker,
        )


async def seed_supplemental_journey(
    connection,
    profile: SeedProfile,
    scenario: str,
    patient_uid: str,
    doctor_uid: str,
    reference: datetime,
    medicine_ids: list,
    tracker=None,
    calendar_reference=None,
    calendar_days=DEFAULT_UAT_CALENDAR_DAYS,
) -> None:
    """Expand one base journey with pagination, history, and module fixtures."""
    patient_id = await _user_id(connection, patient_uid)
    doctor_id = await _user_id(connection, doctor_uid)
    base_consultation = demo_id("consultation", scenario=scenario)
    extra_consultations = await _seed_grants_and_consultations(
        connection,
        profile,
        scenario,
        patient_id,
        doctor_id,
        reference,
        tracker,
    )
    prescriptions, items_by_rx = await _seed_prescriptions(
        connection,
        profile,
        scenario,
        patient_id,
        doctor_id,
        base_consultation,
        medicine_ids,
        reference,
        tracker,
    )
    await _seed_schedules_and_doses(
        connection,
        profile,
        scenario,
        patient_id,
        prescriptions,
        items_by_rx,
        reference,
        tracker,
    )
    if calendar_reference is not None:
        await seed_uat_calendar(
            connection,
            profile,
            scenario,
            patient_id,
            items_by_rx[0][1],
            calendar_reference,
            tracker,
            calendar_days=calendar_days,
        )
    report_ids = await _seed_reports(connection, profile, scenario, patient_id, reference, tracker)
    vaccine_ids = await _seed_measurements_and_vaccinations(
        connection, profile, scenario, patient_id, reference, tracker
    )
    await _seed_history(
        connection,
        profile,
        scenario,
        patient_id,
        doctor_id,
        extra_consultations[0][1] if extra_consultations else base_consultation,
        reference,
        tracker,
    )
    await _seed_templates(connection, profile, scenario, doctor_id, medicine_ids, tracker)
    await _seed_dispensing(connection, profile, scenario, reference, tracker)
    await _seed_retry_ocr_jobs(connection, profile, scenario, patient_id, tracker)
    await _seed_notifications(
        connection,
        profile,
        scenario,
        patient_id,
        report_ids,
        vaccine_ids,
        reference,
        tracker,
    )
