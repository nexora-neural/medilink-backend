"""Profile-specific database and private-file integrity checks."""

import hashlib
from pathlib import Path
from typing import Any
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncConnection

from app.database.base import Base
from app.database.seed_demo import sample_id
from app.database.seed_synthetic_journeys import demo_id
from app.database.seeding.assets import planned_assets
from app.database.seeding.identifiers import seed_id
from app.database.seeding.profiles import SeedProfile
from app.database.seeding.test_accounts import mapped_uid


def _expected_ids(profile: SeedProfile) -> dict[str, list]:
    result: dict[str, list] = {}

    def add(table: str, *identifiers):
        result.setdefault(table, []).extend(identifiers)

    extra_history_per_patient = (
        max(0, profile.clinical_history_count - profile.patient_count * 4) // profile.patient_count
    )
    for index in range(profile.patient_count):
        scenario = f"{profile.name}:{index:04d}"
        add(
            "medicines",
            demo_id("medicine", scenario=scenario),
            demo_id("medicine-second", scenario=scenario),
        )
        add(
            "prescriptions",
            demo_id("prescription", scenario=scenario),
            demo_id("patient-prescription", scenario=scenario),
            *(
                seed_id(profile.name, "prescription", f"{scenario}:extra:{rx_index:02d}")
                for rx_index in range(profile.extra_prescriptions_per_patient)
            ),
        )
        add(
            "prescription_items",
            demo_id("item", scenario=scenario),
            demo_id("item-second", scenario=scenario),
            demo_id("patient-item", scenario=scenario),
            *(
                seed_id(
                    profile.name,
                    "prescription-item",
                    f"{scenario}:extra:{rx_index:02d}:{item_index:02d}",
                )
                for rx_index in range(profile.extra_prescriptions_per_patient)
                for item_index in range(4)
            ),
        )
        add(
            "reports",
            demo_id("report", scenario=scenario),
            *(
                seed_id(profile.name, "report", f"{scenario}:report:{report_index:02d}")
                for report_index in range(profile.extra_reports_per_patient)
            ),
        )
        add(
            "report_identities",
            *(
                seed_id(profile.name, "report-identity", f"{scenario}:{report_index:02d}")
                for report_index in range(profile.extra_reports_per_patient)
            ),
        )
        add(
            "lab_upload_requests",
            *(
                seed_id(profile.name, "lab-upload-request", f"{scenario}:report:{report_index:02d}")
                for report_index in range(profile.extra_reports_per_patient)
            ),
            seed_id(profile.name, "lab-upload-request", f"{scenario}:expired"),
            seed_id(profile.name, "lab-upload-request", f"{scenario}:revoked"),
        )
        add(
            "documents",
            demo_id("report-document", scenario=scenario),
            demo_id("ocr-document", scenario=scenario),
            *(
                seed_id(profile.name, "document", f"{scenario}:report:{report_index:02d}")
                for report_index in range(profile.extra_reports_per_patient)
            ),
            *(
                seed_id(profile.name, "document", f"{scenario}:ocr-retry:{retry_index:04d}")
                for retry_index in range(profile.extra_ocr_jobs_per_patient)
            ),
        )
        add(
            "dose_occurrences",
            *(
                demo_id(name, scenario=scenario)
                for name in (
                    "dose",
                    "dose-taken-earlier",
                    "dose-skipped",
                    "dose-unreported",
                    "dose-upcoming",
                )
            ),
            *(
                seed_id(profile.name, "dose-occurrence", f"{scenario}:{dose_index:04d}")
                for dose_index in range(profile.extra_occurrences_per_patient)
            ),
        )
        add(
            "medication_logs",
            demo_id("dose-log", scenario=scenario),
            demo_id("dose-taken-earlier-log", scenario=scenario),
            demo_id("dose-skipped-log", scenario=scenario),
            *(
                seed_id(profile.name, "medication-log", f"{scenario}:{log_index:04d}")
                for log_index in range(profile.extra_logs_per_patient)
            ),
        )
        add(
            "medication_schedules",
            demo_id("schedule", scenario=scenario),
            *(
                seed_id(profile.name, "medication-schedule", f"{scenario}:{index:02d}")
                for index in range(min(2, profile.extra_prescriptions_per_patient))
            ),
        )
        add(
            "schedule_times",
            demo_id("schedule-time", scenario=scenario),
            *(
                seed_id(profile.name, "schedule-time", f"{scenario}:{index:02d}")
                for index in range(min(2, profile.extra_prescriptions_per_patient))
            ),
        )
        add(
            "access_grants",
            demo_id("grant", scenario=scenario),
            *(
                seed_id(profile.name, "access-grant", f"{scenario}:{index:02d}")
                for index in range(profile.extra_consultations_per_patient)
            ),
        )
        add(
            "consultations",
            demo_id("consultation", scenario=scenario),
            *(
                seed_id(profile.name, "consultation", f"{scenario}:{index:02d}")
                for index in range(profile.extra_consultations_per_patient)
            ),
        )
        add(
            "measurements",
            *(
                demo_id(name, scenario=scenario)
                for name in ("weight", "blood_glucose", "weight-history-1", "weight-history-2")
            ),
            *(
                seed_id(profile.name, "measurement", f"{scenario}:{index:03d}")
                for index in range(profile.extra_measurements_per_patient)
            ),
        )
        add(
            "vaccinations",
            demo_id("vaccination", scenario=scenario),
            *(
                seed_id(profile.name, "vaccination", f"{scenario}:{index:02d}")
                for index in range(profile.extra_vaccinations_per_patient)
            ),
        )
        add(
            "prescription_templates",
            demo_id("template", scenario=scenario),
            *(
                seed_id(profile.name, "prescription-template", f"{scenario}:{index:02d}")
                for index in range(profile.extra_templates_per_patient)
            ),
        )
        add(
            "prescription_template_items",
            demo_id("template-item", scenario=scenario),
            *(
                seed_id(profile.name, "prescription-template-item", f"{scenario}:{index:02d}")
                for index in range(profile.extra_templates_per_patient)
            ),
        )
        add(
            "prescription_ocr_jobs",
            demo_id("ocr-failed", scenario=scenario),
            *(
                seed_id(profile.name, "ocr-job", f"{scenario}:retry:{index:04d}")
                for index in range(profile.extra_ocr_jobs_per_patient)
            ),
        )
        add(
            "dispensing_events",
            demo_id("historical-dispensing", scenario=scenario),
            seed_id(profile.name, "dispensing-event", scenario),
        )
        add(
            "dispensing_items",
            demo_id("historical-dispensing-item", scenario=scenario),
            seed_id(profile.name, "dispensing-item", scenario),
        )
        add(
            "notifications",
            *(
                seed_id(profile.name, "notification", f"{scenario}:{index:02d}")
                for index in range(profile.notifications_per_patient)
            ),
        )
        add(
            "conditions",
            demo_id("condition", scenario=scenario),
            *(
                seed_id(profile.name, "clinical-history", f"{scenario}:{index:02d}")
                for index in range(extra_history_per_patient)
                if index % 4 == 0
            ),
        )
        add(
            "diagnoses",
            demo_id("diagnosis", scenario=scenario),
            *(
                seed_id(profile.name, "clinical-history", f"{scenario}:{index:02d}")
                for index in range(extra_history_per_patient)
                if index % 4 == 1
            ),
        )
        add(
            "allergies",
            demo_id("allergy", scenario=scenario),
            *(
                seed_id(profile.name, "clinical-history", f"{scenario}:{index:02d}")
                for index in range(extra_history_per_patient)
                if index % 4 == 2
            ),
        )
        add(
            "clinical_notes",
            demo_id("note", scenario=scenario),
            *(
                seed_id(profile.name, "clinical-history", f"{scenario}:{index:02d}")
                for index in range(extra_history_per_patient)
                if index % 4 == 3
            ),
        )
    for index in range(max(0, profile.medicine_count - profile.patient_count * 2)):
        add("medicines", seed_id(profile.name, "medicine", f"{index:04d}"))
    for index in range(profile.application_count):
        add(
            "documents",
            seed_id(profile.name, "verification-document", f"{index:04d}"),
        )
    for index in range(max(0, profile.application_count - 3)):
        add(
            "verification_applications",
            seed_id(profile.name, "verification-application", f"{index:04d}"),
        )
    for role in ("doctor", "pharmacist", "lab_staff"):
        add("verification_applications", sample_id("verification", role))
    for index in range(profile.patient_count):
        for report_index in range(profile.extra_reports_per_patient):
            add(
                "documents",
                seed_id(
                    profile.name,
                    "document",
                    f"{profile.name}:{index:04d}:report:{report_index:02d}",
                ),
            )
    for index in range(profile.patient_count):
        for retry_index in range(profile.extra_ocr_jobs_per_patient):
            add(
                "documents",
                seed_id(
                    profile.name,
                    "document",
                    f"{profile.name}:{index:04d}:ocr-retry:{retry_index:04d}",
                ),
            )
    return result


async def _count(connection: AsyncConnection, table_name: str, ids: list) -> int:
    if not ids:
        return 0
    table = Base.metadata.tables[table_name]
    return int(
        await connection.scalar(select(func.count()).select_from(table).where(table.c.id.in_(ids)))
        or 0
    )


async def verify_profile(
    connection: AsyncConnection,
    profile: SeedProfile,
    account_uids: dict[str, list[str]],
    storage_root: Path,
) -> list[dict[str, Any]]:
    """Verify profile-specific entity counts and every expected document's bytes."""
    checks = []
    user_table = Base.metadata.tables["users"]
    role_table = Base.metadata.tables["roles"]
    assignment_table = Base.metadata.tables["user_roles"]
    for role, expected_uids in account_uids.items():
        user_ids = (
            (
                await connection.execute(
                    select(user_table.c.id)
                    .join(assignment_table, assignment_table.c.user_id == user_table.c.id)
                    .join(role_table, role_table.c.id == assignment_table.c.role_id)
                    .where(
                        user_table.c.firebase_uid.in_(expected_uids),
                        role_table.c.code == role,
                        assignment_table.c.revoked_at.is_(None),
                    )
                )
            )
            .scalars()
            .all()
        )
        checks.append(
            {
                "name": f"{role} accounts",
                "expected": len(expected_uids),
                "actual": len(user_ids),
                "passed": len(user_ids) == len(expected_uids),
            }
        )
    expected = _expected_ids(profile)
    for table_name, ids in expected.items():
        actual = await _count(connection, table_name, ids)
        checks.append(
            {
                "name": table_name,
                "expected": len(set(ids)),
                "actual": actual,
                "passed": actual == len(set(ids)),
            }
        )

    empty_patient_uid = mapped_uid(f"seed:{profile.name}:patient:998")
    empty_patient_id = await connection.scalar(
        select(user_table.c.id).where(user_table.c.firebase_uid == empty_patient_uid)
    )
    empty_profile_exists = False
    empty_patient_rows = 0
    empty_patient_active = False
    if empty_patient_id is not None:
        empty_patient_active = (
            await connection.scalar(
                select(user_table.c.status).where(user_table.c.id == empty_patient_id)
            )
        ) == "active"
        patient_profiles = Base.metadata.tables["patient_profiles"]
        empty_profile_exists = bool(
            await connection.scalar(
                select(func.count())
                .select_from(patient_profiles)
                .where(patient_profiles.c.user_id == empty_patient_id)
            )
        )
        for table in Base.metadata.tables.values():
            patient_columns = [
                column
                for column in table.c
                if any(
                    foreign_key.column.table.name == "patient_profiles"
                    and foreign_key.column.name == "user_id"
                    for foreign_key in column.foreign_keys
                )
            ]
            for column in patient_columns:
                empty_patient_rows += int(
                    await connection.scalar(
                        select(func.count()).select_from(table).where(column == empty_patient_id)
                    )
                    or 0
                )
    checks.append(
        {
            "name": "active empty-state patient account",
            "expected": "active patient with no patient-linked records",
            "actual": {
                "active": empty_patient_active,
                "profile_exists": empty_profile_exists,
                "linked_rows": empty_patient_rows,
            },
            "passed": empty_patient_active and empty_profile_exists and empty_patient_rows == 0,
        }
    )

    assets = planned_assets(profile)
    documents = Base.metadata.tables["documents"]
    document_ids = [UUID(key) for key in assets]
    doc_rows = (
        (
            await connection.execute(
                select(
                    documents.c.id,
                    documents.c.storage_key,
                    documents.c.media_type,
                    documents.c.byte_size,
                    documents.c.sha256,
                ).where(documents.c.id.in_(document_ids))
            )
        )
        .mappings()
        .all()
    )
    doc_map = {row["id"]: row for row in doc_rows}
    file_ok = True
    for key, asset in assets.items():
        identifier = UUID(key)
        row = doc_map.get(identifier)
        expected_digest = hashlib.sha256(asset.content).hexdigest()
        path = storage_root / key
        physical_digest = (
            hashlib.sha256(path.read_bytes()).hexdigest()
            if path.is_file() and not path.is_symlink()
            else None
        )
        if (
            row is None
            or row["storage_key"] != key
            or row["media_type"] != asset.media_type
            or row["byte_size"] != len(asset.content)
            or row["sha256"] != expected_digest
            or physical_digest != expected_digest
        ):
            file_ok = False
            break
    checks.append(
        {
            "name": "document metadata and private file integrity",
            "expected": len(assets),
            "actual": len(doc_rows),
            "passed": file_ok and len(doc_rows) == len(assets),
        }
    )
    return checks
