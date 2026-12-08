"""Create deterministic local identities, organizations, and verification examples."""

import hashlib
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from app.database.base import Base
from app.database.seed_demo import sample_id
from app.database.seeding.assets import make_asset
from app.database.seeding.identifiers import seed_id
from app.database.seeding.profiles import SeedProfile
from app.database.seeding.test_accounts import (
    ACCOUNTS,
    enabled,
    mapped_uid,
    user_values,
    verification_for,
)

PROFESSIONAL_ROLES = ("doctor", "pharmacist", "lab_staff")
ORGANIZATION_TYPES = ("clinic", "hospital", "pharmacy", "laboratory", "other")
FICTIONAL_NAMES = (
    "Nadeesha Perera",
    "Kasun Silva",
    "Tharindu Jayasinghe",
    "Malini Fernando",
    "Isuru Bandara",
    "Sanduni Wijesinghe",
    "Ravindu Senanayake",
    "Imesha Gunawardena",
    "Chamath Wickramasinghe",
    "Dilini Samarasinghe",
)


async def _insert_if_missing(connection, table_name, values, key, tracker=None):
    if table_name == "users":
        values = user_values(values)
    table = Base.metadata.tables[table_name]
    identity = {field: values[field] for field in key}
    existing = (
        (await connection.execute(select(table).filter_by(**identity))).mappings().one_or_none()
    )
    if existing is not None:
        for field, value in values.items():
            if field in key or field.endswith("_id") or field == "firebase_uid":
                if existing[field] != value:
                    raise RuntimeError(f"Synthetic {table_name} identity collision")
        if tracker is not None:
            tracker.record_existing()
        return False
    await connection.execute(table.insert().values(**values))
    if tracker is not None:
        await tracker.record_insert(connection, table_name, {field: values[field] for field in key})
    return True


async def _role_id(connection, role: str) -> int:
    identifier = await connection.scalar(
        select(Base.metadata.tables["roles"].c.id).where(
            Base.metadata.tables["roles"].c.code == role
        )
    )
    if identifier is None:
        raise RuntimeError("Seed roles are missing; run the shared demo foundation first")
    return identifier


async def _ensure_account(connection, profile_name: str, role: str, index: int, now, tracker=None):
    tables = Base.metadata.tables
    uid = f"seed:{profile_name}:{role}:{index:03d}"
    user_id = seed_id(profile_name, "user", f"{role}:{index:03d}")
    table = tables["users"]
    existing = (
        (await connection.execute(select(table).where(table.c.firebase_uid == mapped_uid(uid))))
        .mappings()
        .one_or_none()
    )
    if existing is not None and existing["id"] != user_id:
        raise RuntimeError(f"Synthetic {role} account identity collision")

    account_status = "active"
    if role == "patient" and index == 999:
        account_status = "suspended"
    if role in {"pharmacist", "lab_staff"}:
        account_status = ("pending", "suspended", "active", "active", "active")[(index - 1) % 5]
    await _insert_if_missing(
        connection,
        "users",
        {
            "id": user_id,
            "firebase_uid": uid,
            "email": f"seed.{profile_name}.{role}.{index:03d}@example.invalid",
            "display_name": FICTIONAL_NAMES[(index - 1) % len(FICTIONAL_NAMES)],
            "status": account_status,
        },
        ("id",),
        tracker,
    )
    await _insert_if_missing(
        connection,
        "user_roles",
        {"user_id": user_id, "role_id": await _role_id(connection, role)},
        ("user_id", "role_id"),
        tracker,
    )

    if role == "patient":
        await _insert_if_missing(
            connection,
            "patient_profiles",
            {
                "user_id": user_id,
                "date_of_birth": datetime(1985 + (index % 20), 1 + (index % 12), 1).date(),
                "sex": "female" if index % 2 else "male",
                "emergency_contact_name": FICTIONAL_NAMES[index % len(FICTIONAL_NAMES)],
                "notification_preferences": {"dose_reminders": True, "reports": True},
            },
            ("user_id",),
            tracker,
        )
    elif role in PROFESSIONAL_ROLES:
        status = (
            "approved"
            if role == "doctor"
            else ("pending", "suspended", "approved", "rejected", "more_info_requested")[
                (index - 1) % 5
            ]
        )
        await _insert_if_missing(
            connection,
            "professional_profiles",
            {
                "user_id": user_id,
                "role": role,
                "doctor_reference": f"SYNTH-{profile_name.upper()}-DOC-{index:03d}"
                if role == "doctor"
                else None,
                "registration_number": f"SYNTH-{role.upper()}-{index:03d}",
                "workplace": f"Synthetic {role.replace('_', ' ').title()} Centre {index:02d}",
                "qualifications": "Fictional test profile",
                "specialty": "Synthetic general practice" if role == "doctor" else None,
                "verification_status": verification_for(uid, status),
            },
            ("user_id",),
            tracker,
        )
    return user_id, mapped_uid(uid)


async def seed_identities(connection, profile: SeedProfile, tracker=None) -> dict[str, list[str]]:
    """Create the profile's account cohort while retaining the legacy foundation rows."""
    now = datetime.now(UTC)
    counts = {
        "patient": profile.patient_count,
        "doctor": profile.doctor_count,
        "pharmacist": profile.pharmacist_count,
        "lab_staff": profile.lab_staff_count,
        "admin": profile.admin_count,
        "super_admin": profile.super_admin_count,
    }
    account_uids: dict[str, list[str]] = {
        "patient": ["synthetic:ml26:patient"],
        "doctor": ["synthetic:ml26:doctor"],
        "pharmacist": ["synthetic:ml26:pharmacist", "synthetic:ml123:pharmacist"],
        "lab_staff": ["synthetic:ml26:lab_staff", "synthetic:ml123:lab_staff"],
        "admin": ["synthetic:ml26:admin"],
        "super_admin": ["synthetic:ml26:super_admin"],
    }
    for role, target_count in counts.items():
        shared_count = len(account_uids[role])
        profile_accounts = []
        for index in range(1, max(0, target_count - shared_count) + 1):
            _, uid = await _ensure_account(connection, profile.name, role, index, now, tracker)
            profile_accounts.append(uid)
        account_uids[role].extend(profile_accounts)

    # Keep an active empty-state account and a suspended negative fixture outside the cohort.
    await _ensure_account(connection, profile.name, "patient", 998, now, tracker)
    await _ensure_account(connection, profile.name, "patient", 999, now, tracker)

    if enabled():
        for account in ACCOUNTS:
            source = account.source.format(profile=profile.name)
            if source.startswith(f"seed:{profile.name}:"):
                await _ensure_account(
                    connection,
                    profile.name,
                    account.role,
                    int(source.rsplit(":", 1)[1]),
                    now,
                    tracker,
                )
    account_uids = {role: [mapped_uid(uid) for uid in uids] for role, uids in account_uids.items()}

    # The two organization records are shared with the existing patient journey seed.
    profile_org_ids = []
    for index in range(max(0, profile.organization_count - 2)):
        organization_number = index + 1
        org_id = seed_id(profile.name, "organization", f"{organization_number:03d}")
        profile_org_ids.append(org_id)
        org_type = ORGANIZATION_TYPES[(organization_number - 1) % len(ORGANIZATION_TYPES)]
        org_name = f"Synthetic {org_type.title()} {profile.name.title()} {organization_number:03d}"
        await _insert_if_missing(
            connection,
            "organizations",
            {
                "id": org_id,
                "name": org_name,
                "type": org_type,
                "registration_ref": f"SYNTH-{profile.name.upper()}-ORG-{organization_number:03d}",
                "status": "active" if organization_number % 6 else "pending",
            },
            ("id",),
            tracker,
        )

    org_ids = profile_org_ids
    professional_profiles = Base.metadata.tables["professional_profiles"]
    user_roles = Base.metadata.tables["user_roles"]
    roles = Base.metadata.tables["roles"]
    users = Base.metadata.tables["users"]
    # The older journey seed creates its shared ``synthetic:ml*`` accounts
    # during the first patient scenario. Including them here makes this list
    # grow between the initial apply and a rerun, which can reassign stable
    # application IDs to a different professional. Profile-owned identities
    # have a stable, deterministic cohort and are sufficient for these
    # profile-specific organizations and verification applications.
    uids = {
        uid
        for role in PROFESSIONAL_ROLES
        for uid in account_uids[role]
        if uid not in {mapped_uid(f"synthetic:ml26:{role}"), mapped_uid(f"synthetic:ml123:{role}")}
    }
    if enabled():
        uids.update(
            mapped_uid(account.source.format(profile=profile.name))
            for account in ACCOUNTS
            if account.role in PROFESSIONAL_ROLES and account.source.startswith("seed:")
        )
    professional_ids = (
        await connection.execute(
            select(users.c.id, roles.c.code, professional_profiles.c.verification_status)
            .join(user_roles, users.c.id == user_roles.c.user_id)
            .join(roles, roles.c.id == user_roles.c.role_id)
            .join(professional_profiles, professional_profiles.c.user_id == users.c.id)
            .where(
                roles.c.code.in_(PROFESSIONAL_ROLES),
                user_roles.c.revoked_at.is_(None),
                users.c.firebase_uid.in_(uids),
            )
            .order_by(users.c.id)
        )
    ).all()
    for user_id, role, verification_status in professional_ids:
        if not org_ids:
            break
        # Assign by the stable user UUID, not the current cohort's row order.
        # Legacy journey accounts may be created after this function's first run;
        # an order-based index would then move existing users to another org and
        # collide with their deterministic membership primary keys on reruns.
        organization_id = org_ids[user_id.int % len(org_ids)]
        if enabled() and role in {"pharmacist", "lab_staff"}:
            org_type = "pharmacy" if role == "pharmacist" else "laboratory"
            organization_id = seed_id(profile.name, "test-organization", org_type)
            await _insert_if_missing(
                connection,
                "organizations",
                {
                    "id": organization_id,
                    "name": f"Synthetic Test {org_type.title()} B",
                    "type": org_type,
                    "status": "active",
                },
                ("id",),
                tracker,
            )

        await _insert_if_missing(
            connection,
            "organization_memberships",
            {
                "id": seed_id(profile.name, "membership", str(user_id)),
                "organization_id": organization_id,
                "user_id": user_id,
                "role": role,
                "status": "approved" if verification_status == "approved" else "pending",
                "verified_at": now if verification_status == "approved" else None,
            },
            ("organization_id", "user_id", "role"),
            tracker,
        )

    if enabled():
        from app.database.seeding.test_accounts import seed_extra_profiles

        await seed_extra_profiles(connection, profile.name, now, tracker)
    await _seed_applications(connection, profile, professional_ids, now, tracker)
    return account_uids


async def _seed_applications(connection, profile, professional_ids, now, tracker=None) -> None:
    # The legacy foundation contributes three shared applications.
    missing = max(0, profile.application_count - 3)
    if not professional_ids:
        raise RuntimeError("Synthetic professional accounts are missing")
    users = Base.metadata.tables["users"]
    user_roles = Base.metadata.tables["user_roles"]
    roles = Base.metadata.tables["roles"]
    admin_id = await connection.scalar(
        select(users.c.id)
        .join(user_roles, users.c.id == user_roles.c.user_id)
        .join(roles, roles.c.id == user_roles.c.role_id)
        .where(roles.c.code == "admin")
        .order_by(users.c.id)
        .limit(1)
    )
    if admin_id is None:
        raise RuntimeError("Synthetic admin reviewer is missing")
    decisions = {"approved", "rejected", "more_info_requested", "suspended"}
    application_rows = []
    table = Base.metadata.tables["verification_applications"]
    for role in PROFESSIONAL_ROLES:
        application_id = sample_id("verification", role)
        application = (
            (
                await connection.execute(
                    select(table.c.id, table.c.user_id, table.c.role).where(
                        table.c.id == application_id
                    )
                )
            )
            .mappings()
            .one_or_none()
        )
        if application is not None:
            application_rows.append(application)

    application_professionals = professional_ids
    if enabled():
        # Do not create a submitted application for an account explicitly seeded
        # as not_submitted. For shared test identities, supplemental applications
        # should reflect the account's verification state instead of assigning a
        # conflicting random decision that can appear as the latest application.
        application_professionals = [
            row for row in professional_ids if row[2] != "not_submitted"
        ]
        if not application_professionals:
            raise RuntimeError("Synthetic professional accounts are missing")

    for index in range(missing):
        user_id, role, verification_status = application_professionals[
            index % len(application_professionals)
        ]
        status = (
            verification_status
            if enabled()
            else ("pending", "approved", "rejected", "more_info_requested", "suspended")[
                index % 5
            ]
        )
        application_id = seed_id(profile.name, "verification-application", f"{index:04d}")
        await _insert_if_missing(
            connection,
            "verification_applications",
            {
                "id": application_id,
                "user_id": user_id,
                "role": role,
                "registration_number": f"SYNTH-APP-{index:04d}",
                "workplace": "Fictional training centre",
                "status": status,
                "submitted_at": now - timedelta(days=20 - index % 20),
                "reviewed_by": admin_id if status in decisions else None,
                "reviewed_at": now - timedelta(days=2) if status in decisions else None,
                "review_reason": "Synthetic QA decision" if status in decisions else None,
            },
            ("id",),
            tracker,
        )
        application_rows.append({"id": application_id, "user_id": user_id, "role": role})
        if status in decisions:
            await _insert_if_missing(
                connection,
                "verification_decisions",
                {
                    "id": seed_id(profile.name, "verification-decision", f"{index:04d}"),
                    "application_id": application_id,
                    "reviewer_user_id": admin_id,
                    "decision": status,
                    "reason": "Synthetic QA decision",
                },
                ("id",),
                tracker,
            )

    for index, application in enumerate(application_rows[: profile.application_count]):
        asset_scenario = f"{profile.name}:{index:04d}"
        asset = make_asset(profile.name, asset_scenario, "verification")
        document_id = seed_id(profile.name, "verification-document", f"{index:04d}")
        await _insert_if_missing(
            connection,
            "documents",
            {
                "id": document_id,
                "owner_user_id": application["user_id"],
                "uploaded_by": application["user_id"],
                "source": application["role"],
                "document_type": "verification_evidence",
                "original_filename": asset.filename,
                "storage_key": document_id.hex,
                "media_type": asset.media_type,
                "byte_size": len(asset.content),
                "sha256": hashlib.sha256(asset.content).hexdigest(),
            },
            ("id",),
            tracker,
        )
        await _insert_if_missing(
            connection,
            "verification_application_documents",
            {
                "application_id": application["id"],
                "document_id": document_id,
                "attached_by": application["user_id"],
            },
            ("application_id", "document_id"),
            tracker,
        )
