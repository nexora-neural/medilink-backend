"""Safety and isolation of the opt-in shared test identities."""

import json
from pathlib import Path

import pytest

from app.database.seeding.test_accounts import (
    ACCOUNTS,
    bind_accounts,
    load_manifest,
    mapped_uid,
    user_values,
    verification_for,
)


def manifest():
    return {
        "project_id": "test-project",
        "accounts": {a.name: {"email": a.email, "uid": f"firebase-{a.name}"} for a in ACCOUNTS},
    }


def test_bindings_are_scoped_and_preserve_distinct_professional_states():
    data = manifest()
    with bind_accounts(data, "qa"):
        assert mapped_uid("synthetic:ml26:patient") == "firebase-patient-a"
        assert mapped_uid("seed:qa:patient:998") == "firebase-patient-empty"
        assert verification_for("seed:qa:doctor:902", "approved") == "not_submitted"
        values = user_values({"firebase_uid": "seed:qa:doctor:905", "status": "active"})
        assert values["status"] == "suspended"
        assert values["email"] == "nexora.io.dev+doctor-suspended@gmail.com"
        assert mapped_uid("unrelated-user") == "unrelated-user"
    assert mapped_uid("synthetic:ml26:patient") == "synthetic:ml26:patient"


@pytest.mark.parametrize("problem", ["project", "password", "duplicate", "missing", "email"])
def test_manifest_rejects_wrong_project_credentials_and_identity_collisions(tmp_path, problem):
    data = manifest()
    if problem == "project":
        data["project_id"] = "another-project"
    elif problem == "password":
        data["accounts"]["patient-a"]["password"] = "must-not-be-here"
    elif problem == "duplicate":
        data["accounts"]["patient-b"]["uid"] = data["accounts"]["patient-a"]["uid"]
    elif problem == "missing":
        del data["accounts"]["patient-empty"]
    else:
        data["accounts"]["patient-a"]["email"] = "unrelated@example.invalid"
    path = tmp_path / "accounts.json"
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError):
        load_manifest(path, "test-project")


def test_checked_in_manifest_contains_all_roles_and_no_credentials():
    path = Path("app/database/seeding/shared_test_accounts.json")
    data = load_manifest(path, "project-medilink-a22e7")
    assert len(data["accounts"]) == 22
    assert {a.role for a in ACCOUNTS} == {
        "patient",
        "doctor",
        "pharmacist",
        "lab_staff",
        "admin",
        "super_admin",
    }
