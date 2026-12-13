"""Safety and isolation of the opt-in shared test identities."""

import json
from pathlib import Path

import pytest

from app.database.seeding.test_accounts import (
    ACCOUNTS,
    PASSWORD_RESET_ACCOUNTS,
    bind_accounts,
    load_manifest,
    load_password_reset_manifest,
    mapped_uid,
    user_values,
    verification_for,
)


def manifest():
    return {
        "project_id": "test-project",
        "accounts": {a.name: {"email": a.email, "uid": f"firebase-{a.name}"} for a in ACCOUNTS},
    }


def reset_manifest():
    return {
        "project_id": "test-project",
        "accounts": {
            a.name: {"email": a.email, "uid": f"firebase-{a.name}"} for a in PASSWORD_RESET_ACCOUNTS
        },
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


def test_password_reset_accounts_are_separate_and_cover_all_roles():
    assert len(ACCOUNTS) == 22
    assert len(PASSWORD_RESET_ACCOUNTS) == 6
    assert {a.role for a in PASSWORD_RESET_ACCOUNTS} == {
        "patient",
        "doctor",
        "pharmacist",
        "lab_staff",
        "admin",
        "super_admin",
    }
    assert not ({a.email for a in ACCOUNTS} & {a.email for a in PASSWORD_RESET_ACCOUNTS})


def test_password_reset_manifest_validates_and_binds_independently(tmp_path):
    data = reset_manifest()
    path = tmp_path / "reset-accounts.json"
    path.write_text(json.dumps(data))
    assert len(load_password_reset_manifest(path, "test-project")["accounts"]) == 6
    with bind_accounts(manifest(), "qa", data):
        assert mapped_uid("seed:qa:patient:997") == "firebase-ml286-reset-patient"
        assert mapped_uid("seed:qa:doctor:900") == "firebase-ml286-reset-doctor"
        assert mapped_uid("seed:qa:super_admin:997") == "firebase-ml286-reset-super-admin"
        assert mapped_uid("synthetic:ml26:patient") == "firebase-patient-a"
    assert mapped_uid("seed:qa:patient:997") == "seed:qa:patient:997"


@pytest.mark.parametrize("problem", ["project", "missing", "duplicate", "email", "password"])
def test_password_reset_manifest_rejects_mismatches_and_credentials(tmp_path, problem):
    data = reset_manifest()
    if problem == "project":
        data["project_id"] = "another-project"
    elif problem == "missing":
        del data["accounts"]["ml286-reset-patient"]
    elif problem == "duplicate":
        data["accounts"]["ml286-reset-doctor"]["uid"] = data["accounts"]["ml286-reset-patient"][
            "uid"
        ]
    elif problem == "email":
        data["accounts"]["ml286-reset-patient"]["email"] = "wrong@example.invalid"
    else:
        data["accounts"]["ml286-reset-patient"]["password"] = "never-commit-this"
    path = tmp_path / "reset-accounts.json"
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError):
        load_password_reset_manifest(path, "test-project")


def test_checked_in_password_reset_manifest_contains_no_credentials():
    path = Path("app/database/seeding/password_reset_test_accounts.json")
    data = load_password_reset_manifest(path, "project-medilink-a22e7")
    assert len(data["accounts"]) == 6
    assert all(set(entry) == {"email", "uid"} for entry in data["accounts"].values())
