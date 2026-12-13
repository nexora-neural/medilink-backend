"""Provisioning preflight and private-output safety tests."""

import stat

import pytest
from firebase_admin import auth

from app.database.provision_test_accounts import inspect_existing_accounts, private_json
from app.database.seeding.test_accounts import PASSWORD_RESET_ACCOUNTS


def test_preflight_reuses_only_the_expected_firebase_identity(monkeypatch):
    account = PASSWORD_RESET_ACCOUNTS[0]
    expected = type("FirebaseUser", (), {"uid": f"medilink-seed-{account.name}"})()

    def by_email(email, app):
        if email == account.email:
            return expected
        raise auth.UserNotFoundError("missing")

    def by_uid(uid, app):
        raise auth.UserNotFoundError("missing")

    monkeypatch.setattr("app.database.provision_test_accounts.auth.get_user_by_email", by_email)
    monkeypatch.setattr("app.database.provision_test_accounts.auth.get_user", by_uid)
    assert inspect_existing_accounts((account,), object()) == {account.name: expected}


@pytest.mark.parametrize("collision", ["email", "uid"])
def test_preflight_rejects_email_or_uid_collision_before_provisioning(monkeypatch, collision):
    account = PASSWORD_RESET_ACCOUNTS[0]
    calls = []

    def by_email(email, app):
        calls.append(("email", email))
        if collision == "email":
            return type("FirebaseUser", (), {"uid": "unrelated-user"})()
        raise auth.UserNotFoundError("missing")

    def by_uid(uid, app):
        calls.append(("uid", uid))
        if collision == "uid":
            return type("FirebaseUser", (), {"uid": uid})()
        raise auth.UserNotFoundError("missing")

    monkeypatch.setattr("app.database.provision_test_accounts.auth.get_user_by_email", by_email)
    monkeypatch.setattr("app.database.provision_test_accounts.auth.get_user", by_uid)
    with pytest.raises(ValueError, match="collision"):
        inspect_existing_accounts((account,), object())
    assert calls


def test_private_outputs_are_owner_only_and_never_overwritten(tmp_path):
    destination = tmp_path / "private" / "credentials.json"
    private_json(destination, {"account": {"password": "synthetic-test-only"}})
    assert stat.S_IMODE(destination.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(destination.stat().st_mode) == 0o600
    with pytest.raises(FileExistsError):
        private_json(destination, {})
