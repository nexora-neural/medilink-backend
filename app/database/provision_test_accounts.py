"""Create the named Firebase test users once and export a credentials-free manifest."""

import argparse
import json
import os
import secrets
from pathlib import Path

import firebase_admin
from firebase_admin import auth

from app.database.seeding.test_accounts import ACCOUNTS, PASSWORD_RESET_ACCOUNTS


def private_json(path, data):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.parent.stat().st_mode & 0o077:
        raise PermissionError("Output directory must be private to the current user")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as output:
        json.dump(data, output, indent=2)
        output.write("\n")


def inspect_existing_accounts(accounts, app):
    """Check all reserved destinations before a caller attempts any Firebase write."""
    existing = {}
    for account in accounts:
        uid = f"medilink-seed-{account.name}"
        try:
            user = auth.get_user_by_email(account.email, app=app)
        except auth.UserNotFoundError:
            user = None
        if user and user.uid != uid:
            raise ValueError(f"Existing account collision for {account.name}")
        if user is None:
            try:
                auth.get_user(uid, app=app)
            except auth.UserNotFoundError:
                pass
            else:
                raise ValueError(f"Existing UID collision for {account.name}")
        existing[account.name] = user
    return existing


def main():
    from app.database.seed import _load_local_environment

    _load_local_environment()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-id", required=True)
    parser.add_argument("--account-group", choices=("shared", "password-reset"), default="shared")
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--credentials-output", type=Path, required=True)
    parser.add_argument("--apply", action="store_true", required=True)
    args = parser.parse_args()
    if os.getenv("APP_ENV") not in {"local", "development", "dev", "test"}:
        parser.error("Explicit local/test APP_ENV is required")
    if args.project_id != os.getenv("FIREBASE_PROJECT_ID"):
        parser.error("Explicit project ID must match the configured test project")
    credential_path = os.getenv("GOOGLE_APPLICATION_CREDENTIALS")
    if not credential_path:
        parser.error("Explicit GOOGLE_APPLICATION_CREDENTIALS is required for test provisioning")
    try:
        credential_data = json.loads(Path(credential_path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        parser.error("Firebase service-account credentials could not be read")
    if (
        credential_data.get("type") != "service_account"
        or credential_data.get("project_id") != args.project_id
    ):
        parser.error("Service-account credentials must belong to the explicit test project")
    repo_root = Path(__file__).resolve().parents[2]
    if args.credentials_output.resolve().is_relative_to(repo_root):
        parser.error("Keep the credentials output outside the repository")
    if args.manifest.resolve() == args.credentials_output.resolve():
        parser.error("Manifest and credentials output must be different files")
    if args.manifest.exists() or args.credentials_output.exists():
        parser.error("Output exists; preserve it and choose new output paths")
    app = firebase_admin.initialize_app(options={"projectId": args.project_id})
    accounts = ACCOUNTS if args.account_group == "shared" else PASSWORD_RESET_ACCOUNTS
    manifest = {"project_id": args.project_id, "accounts": {}}
    credentials = {}
    # Read all destinations before any write; never adopt a different existing identity.
    try:
        existing = inspect_existing_accounts(accounts, app)
    except ValueError as error:
        parser.error(f"{error}; no users created")
    # Save generated passwords before provisioning for recovery after partial network failure.
    for account in accounts:
        if existing[account.name] is None:
            credentials[account.name] = {
                "email": account.email,
                "password": secrets.token_urlsafe(24),
            }
    private_json(args.credentials_output, credentials)
    for account in accounts:
        user = existing[account.name]
        if user is None:
            user = auth.create_user(
                uid=f"medilink-seed-{account.name}",
                email=account.email,
                password=credentials[account.name]["password"],
                display_name=f"MediLink Test {account.name}",
                email_verified=False,
                app=app,
            )
        manifest["accounts"][account.name] = {"email": account.email, "uid": user.uid}
    private_json(args.manifest, manifest)
    print(
        f"Test account manifest ready: {len(accounts)} accounts; "
        "passwords stay in the private output"
    )


if __name__ == "__main__":
    main()
