"""Explicit opt-in bindings for shared Firebase test identities, never credentials."""

import json
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path

__test__ = False


@dataclass(frozen=True)
class TestAccount:
    name: str
    role: str
    source: str
    status: str = "active"
    verification: str | None = None

    @property
    def email(self):
        return f"nexora.io.dev+{self.name}@gmail.com"


ACCOUNTS = (
    TestAccount("patient-a", "patient", "synthetic:ml26:patient"),
    TestAccount("patient-b", "patient", "seed:{profile}:patient:001"),
    TestAccount("patient-empty", "patient", "seed:{profile}:patient:998"),
    TestAccount("patient-suspended", "patient", "seed:{profile}:patient:999", "suspended"),
    TestAccount("doctor-approved-a", "doctor", "synthetic:ml26:doctor", verification="approved"),
    TestAccount(
        "doctor-approved-b", "doctor", "seed:{profile}:doctor:001", verification="approved"
    ),
    TestAccount("doctor-pending", "doctor", "seed:{profile}:doctor:901", verification="pending"),
    TestAccount(
        "doctor-not-submitted", "doctor", "seed:{profile}:doctor:902", verification="not_submitted"
    ),
    TestAccount("doctor-rejected", "doctor", "seed:{profile}:doctor:903", verification="rejected"),
    TestAccount(
        "doctor-more-info",
        "doctor",
        "seed:{profile}:doctor:904",
        verification="more_info_requested",
    ),
    TestAccount(
        "doctor-suspended", "doctor", "seed:{profile}:doctor:905", "suspended", "suspended"
    ),
    TestAccount(
        "pharmacist-approved-a", "pharmacist", "synthetic:ml123:pharmacist", verification="approved"
    ),
    TestAccount(
        "pharmacist-approved-b",
        "pharmacist",
        "seed:{profile}:pharmacist:003",
        verification="approved",
    ),
    TestAccount(
        "pharmacist-pending", "pharmacist", "synthetic:ml26:pharmacist", verification="pending"
    ),
    TestAccount(
        "pharmacist-suspended",
        "pharmacist",
        "seed:{profile}:pharmacist:902",
        "suspended",
        "suspended",
    ),
    TestAccount(
        "lab-approved-a", "lab_staff", "synthetic:ml123:lab_staff", verification="approved"
    ),
    TestAccount(
        "lab-approved-b", "lab_staff", "seed:{profile}:lab_staff:003", verification="approved"
    ),
    TestAccount("lab-pending", "lab_staff", "synthetic:ml26:lab_staff", verification="pending"),
    TestAccount(
        "lab-suspended", "lab_staff", "seed:{profile}:lab_staff:902", "suspended", "suspended"
    ),
    TestAccount("admin-active", "admin", "synthetic:ml26:admin"),
    TestAccount("admin-suspended", "admin", "seed:{profile}:admin:902", "suspended"),
    TestAccount("superadmin-active", "super_admin", "synthetic:ml26:super_admin"),
)

# Reserved, isolated identities used only for password-reset workflow testing.
# Their seed sources are outside the regular profile cohorts and existing shared
# account mappings so resetting credentials cannot disrupt normal QA work.
PASSWORD_RESET_ACCOUNTS = (
    TestAccount("ml286-reset-patient", "patient", "seed:{profile}:patient:997"),
    TestAccount(
        "ml286-reset-doctor", "doctor", "seed:{profile}:doctor:900", verification="approved"
    ),
    TestAccount(
        "ml286-reset-pharmacist",
        "pharmacist",
        "seed:{profile}:pharmacist:997",
        verification="approved",
    ),
    TestAccount(
        "ml286-reset-lab-staff",
        "lab_staff",
        "seed:{profile}:lab_staff:997",
        verification="approved",
    ),
    TestAccount("ml286-reset-admin", "admin", "seed:{profile}:admin:997"),
    TestAccount("ml286-reset-super-admin", "super_admin", "seed:{profile}:super_admin:997"),
)
ALL_TEST_ACCOUNTS = ACCOUNTS + PASSWORD_RESET_ACCOUNTS
_BINDINGS = ContextVar("seed_test_account_bindings", default={})


def _load_manifest(path: Path, project_id: str, accounts, label: str):
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("project_id") != project_id or not project_id:
        raise ValueError(f"{label} manifest must match FIREBASE_PROJECT_ID")
    entries = data.get("accounts")
    if not isinstance(entries, dict) or set(entries) != {a.name for a in accounts}:
        raise ValueError(f"{label} manifest must contain exactly its named test accounts")
    uids = set()
    for account in accounts:
        item = entries[account.name]
        if not isinstance(item, dict) or set(item) != {"email", "uid"}:
            raise ValueError("Test account manifest entries require email and uid only")
        if (
            item["email"] != account.email
            or not isinstance(item["uid"], str)
            or not item["uid"].strip()
        ):
            raise ValueError("Test account manifest has an unexpected email or empty UID")
        if item["uid"] in uids:
            raise ValueError("Each test account must have a distinct Firebase UID")
        uids.add(item["uid"])
    return data


def load_manifest(path: Path, project_id: str):
    return _load_manifest(path, project_id, ACCOUNTS, "Shared test account")


def load_password_reset_manifest(path: Path, project_id: str):
    return _load_manifest(path, project_id, PASSWORD_RESET_ACCOUNTS, "Password-reset test account")


@contextmanager
def bind_accounts(manifest, profile, password_reset_manifest=None):
    bindings = {}
    for accounts, selected_manifest in (
        (ACCOUNTS, manifest),
        (PASSWORD_RESET_ACCOUNTS, password_reset_manifest),
    ):
        if selected_manifest:
            for account in accounts:
                bindings[account.source.format(profile=profile)] = {
                    **selected_manifest["accounts"][account.name],
                    "account": account,
                }
    token = _BINDINGS.set(bindings)
    try:
        yield
    finally:
        _BINDINGS.reset(token)


def mapped_uid(uid):
    return _BINDINGS.get().get(uid, {}).get("uid", uid)


def user_values(values):
    binding = _BINDINGS.get().get(values["firebase_uid"])
    if binding:
        return {
            **values,
            "firebase_uid": binding["uid"],
            "email": binding["email"],
            "status": binding["account"].status,
        }
    return values


def verification_for(source_uid, default):
    binding = _BINDINGS.get().get(source_uid)
    return binding["account"].verification if binding else default


def enabled():
    return bool(_BINDINGS.get())


def bound_accounts():
    return tuple(binding["account"] for binding in _BINDINGS.get().values())


async def seed_extra_profiles(connection, profile, now, tracker):
    from app.database.seed_demo import sample_id
    from app.database.seeding.identities import _insert_if_missing

    for account in bound_accounts():
        if account.role not in {"doctor", "pharmacist", "lab_staff"}:
            continue
        if not account.source.startswith("synthetic:ml26:") or account.role == "doctor":
            continue
        await _insert_if_missing(
            connection,
            "professional_profiles",
            {
                "user_id": sample_id("user", account.role),
                "role": account.role,
                "verification_status": account.verification,
                "registration_number": f"SEED-{account.name}",
            },
            ("user_id",),
            tracker,
        )


async def verify_test_accounts(connection, profile):
    from sqlalchemy import select

    from app.database.base import Base

    tables = Base.metadata.tables
    users, roles, assignments = (tables[name] for name in ("users", "roles", "user_roles"))
    checks = []
    for account in bound_accounts():
        uid = mapped_uid(account.source.format(profile=profile))
        row = (
            (
                await connection.execute(
                    select(users.c.id, users.c.email, users.c.status)
                    .join(assignments, assignments.c.user_id == users.c.id)
                    .join(roles, roles.c.id == assignments.c.role_id)
                    .where(
                        users.c.firebase_uid == uid,
                        roles.c.code == account.role,
                        assignments.c.revoked_at.is_(None),
                    )
                )
            )
            .mappings()
            .one_or_none()
        )
        passed = (
            row is not None and row["email"] == account.email and row["status"] == account.status
        )
        if passed and account.verification:
            professionals = tables["professional_profiles"]
            state = await connection.scalar(
                select(professionals.c.verification_status).where(
                    professionals.c.user_id == row["id"]
                )
            )
            passed = state == account.verification
        checks.append({"name": f"test account {account.name}", "passed": bool(passed)})
    return checks


async def seed_test_applications(connection, profile, reference, tracker):
    from sqlalchemy import select

    from app.database.base import Base
    from app.database.seed_demo import sample_id
    from app.database.seeding.identifiers import seed_id
    from app.database.seeding.identities import _insert_if_missing

    users = Base.metadata.tables["users"]
    for account in bound_accounts():
        state = account.verification
        if state is None or state == "not_submitted":
            continue
        user_id = await connection.scalar(
            select(users.c.id).where(
                users.c.firebase_uid == mapped_uid(account.source.format(profile=profile))
            )
        )
        application_id = seed_id(profile, "test-application", account.name)
        reviewed = state != "pending"
        await _insert_if_missing(
            connection,
            "verification_applications",
            {
                "id": application_id,
                "user_id": user_id,
                "role": account.role,
                "registration_number": f"SEED-{account.name}",
                "workplace": "Synthetic QA centre",
                "status": state,
                "submitted_at": reference,
                "reviewed_by": sample_id("user", "admin") if reviewed else None,
                "reviewed_at": reference if reviewed else None,
                "review_reason": "Synthetic test account state" if reviewed else None,
            },
            ("id",),
            tracker,
        )
        if reviewed:
            await _insert_if_missing(
                connection,
                "verification_decisions",
                {
                    "id": seed_id(profile, "test-decision", account.name),
                    "application_id": application_id,
                    "reviewer_user_id": sample_id("user", "admin"),
                    "decision": state,
                    "reason": "Synthetic test account state",
                },
                ("id",),
                tracker,
            )
