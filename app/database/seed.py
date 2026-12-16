"""Safely populate repeatable local MediLink development and QA profiles."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import sys
import tempfile
import time as timer
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

from dotenv import load_dotenv

from app.database.seeding.calendar_config import (
    DEFAULT_UAT_CALENDAR_DAYS,
    MAX_UAT_CALENDAR_DAYS,
)
from app.database.seeding.identifiers import SEED_VERSION


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", choices=("demo", "qa"), default="demo")
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--apply", action="store_true", help="Commit the selected synthetic profile")
    modes.add_argument(
        "--dry-run", action="store_true", help="Run the profile and roll back all database writes"
    )
    modes.add_argument(
        "--verify", action="store_true", help="Check seeded rows, documents and private files"
    )
    modes.add_argument(
        "--reset", action="store_true", help="Preview reset of only manifest-owned seed data"
    )
    modes.add_argument("--list-profiles", action="store_true", help="List available profiles")
    modes.add_argument(
        "--list-scenarios", action="store_true", help="List available workflow scenarios"
    )
    parser.add_argument(
        "--confirm-reset", action="store_true", help="Execute the reset preview shown by --reset"
    )
    parser.add_argument("--reference-date", type=date.fromisoformat, default=date.today())
    parser.add_argument(
        "--uat-calendar",
        action="store_true",
        help="Add medication and vaccination fixtures to a fresh UAT profile",
    )
    parser.add_argument(
        "--calendar-days",
        type=int,
        help=(
            "Medication schedule duration with --uat-calendar "
            f"(1-{MAX_UAT_CALENDAR_DAYS} days; default {DEFAULT_UAT_CALENDAR_DAYS})"
        ),
    )
    parser.add_argument(
        "--account-map", type=Path, help="Local JSON map of scenario account names to Firebase UIDs"
    )
    parser.add_argument(
        "--test-accounts",
        type=Path,
        nargs="?",
        const=Path(__file__).with_name("seeding") / "shared_test_accounts.json",
        help="Bind shared test accounts; optionally supply another manifest path",
    )
    parser.add_argument(
        "--password-reset-accounts",
        type=Path,
        nargs="?",
        const=Path(__file__).with_name("seeding") / "password_reset_test_accounts.json",
        help="Also bind the isolated six-role password-reset test accounts",
    )
    parser.add_argument("--patient-account", default="patient")
    parser.add_argument("--doctor-account", default="doctor")
    parser.add_argument(
        "--json", action="store_true", help="Print machine-readable verification or summary output"
    )
    parser.add_argument("--verbose", action="store_true")
    return parser


def _calendar_days(args: argparse.Namespace) -> int | None:
    if args.calendar_days is not None and not args.uat_calendar:
        raise ValueError("--calendar-days requires --uat-calendar")
    if not args.uat_calendar:
        return None
    days = DEFAULT_UAT_CALENDAR_DAYS if args.calendar_days is None else args.calendar_days
    if not 1 <= days <= MAX_UAT_CALENDAR_DAYS:
        raise ValueError(f"--calendar-days must be between 1 and {MAX_UAT_CALENDAR_DAYS}")
    return days


def _load_local_environment() -> None:
    """Load a developer's local .env before validating the selected target."""
    load_dotenv(dotenv_path=Path.cwd() / ".env", override=False)


def _database_target(engine, storage_root: Path) -> dict[str, str]:
    url = engine.url
    return {
        "host": str(url.host or ""),
        "port": str(url.port or ""),
        "database": str(url.database or ""),
        "username": str(url.username or ""),
        "storage_root": str(storage_root.resolve()),
    }


def _write_reserved_files(storage, planned: dict[str, object]) -> list[Path]:
    created: list[Path] = []
    try:
        for key, asset in planned.items():
            content = asset.content
            path = storage._path(key)
            try:
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                if path.is_symlink() or not path.is_file() or path.read_bytes() != content:
                    raise RuntimeError("Synthetic document storage collision; seed aborted")
            else:
                created.append(path)
                with os.fdopen(fd, "wb") as output:
                    output.write(content)
                    output.flush()
                    os.fsync(output.fileno())
    except BaseException:
        _remove_created_files(storage, created)
        raise
    return created


def _remove_created_files(storage, paths: list[Path]) -> None:
    if not paths:
        return
    root = storage._root()
    for path in paths:
        if path.parent == root and len(path.name) == 32 and path.name.isascii():
            storage._delete(path.name)


def _validate_existing_assets(root: Path, planned: dict[str, object]) -> None:
    """Read-only validation of reserved files before a dry run."""
    for key, asset in planned.items():
        path = root / key
        if path.is_symlink():
            raise RuntimeError("Synthetic document storage collision; seed aborted")
        if path.exists() and (not path.is_file() or path.read_bytes() != asset.content):
            raise RuntimeError("Synthetic document storage collision; seed aborted")


def _ensure_seed_storage(root: Path, ownership) -> None:
    """Refuse to mix generated seed assets with unrelated local uploads."""
    if not root.exists():
        return
    allowed = {".medilink-seed-state.json", ".backup-consistency.lock"}
    for profile_data in ownership.state.get("profiles", {}).values():
        allowed.update(entry["key"] for entry in profile_data.get("files", []))
    unexpected = sorted(entry.name for entry in root.iterdir() if entry.name not in allowed)
    if unexpected:
        raise RuntimeError(
            "PRIVATE_UPLOAD_DIR contains files not owned by the seed system; "
            "select an empty dedicated local storage directory"
        )


def _print(value, as_json: bool):
    if as_json:
        print(json.dumps(value, sort_keys=True, indent=2, default=str))
    else:
        for key, item in value.items():
            print(f"{key}: {item}")


async def _lock_seed_transaction(connection):
    from sqlalchemy import text

    await connection.execute(
        text("SELECT pg_advisory_xact_lock(8675309, hashtext('medilink-local-seed-system'))")
    )


async def _run(args: argparse.Namespace) -> int:
    from app.database.seeding.test_accounts import (
        bind_accounts,
        load_manifest,
        load_password_reset_manifest,
    )

    if (args.test_accounts or args.password_reset_accounts) and args.account_map:
        raise ValueError("Use test-account manifests or --account-map, not both")
    if args.password_reset_accounts and not args.test_accounts:
        args.test_accounts = Path(__file__).with_name("seeding") / "shared_test_accounts.json"
    manifest = (
        load_manifest(args.test_accounts, os.getenv("FIREBASE_PROJECT_ID", ""))
        if args.test_accounts
        else None
    )
    password_reset_manifest = (
        load_password_reset_manifest(
            args.password_reset_accounts, os.getenv("FIREBASE_PROJECT_ID", "")
        )
        if args.password_reset_accounts
        else None
    )
    if password_reset_manifest:
        shared_uids = {entry["uid"] for entry in manifest["accounts"].values()}
        reset_uids = {entry["uid"] for entry in password_reset_manifest["accounts"].values()}
        if shared_uids & reset_uids:
            raise ValueError("Shared and password-reset account manifests must use distinct UIDs")
    test_manifest = (
        {
            "shared": manifest,
            "password_reset": password_reset_manifest,
        }
        if password_reset_manifest
        else manifest
    )
    with bind_accounts(manifest, args.profile, password_reset_manifest):
        return await _run_bound(args, test_manifest)


async def _run_bound(args: argparse.Namespace, test_manifest=None) -> int:
    calendar_days = _calendar_days(args)
    from app.database.seeding.profiles import PROFILES, SCENARIOS

    if args.list_profiles:
        print("\n".join(sorted(PROFILES)))
        return 0
    if args.list_scenarios:
        print("\n".join(sorted(SCENARIOS)))
        return 0
    if args.confirm_reset and not args.reset:
        raise ValueError("--confirm-reset is valid only with --reset")
    if args.account_map and not (args.apply or args.dry_run):
        raise ValueError("--account-map is supported only with --apply or --dry-run")

    from app.database.seeding.preflight import require_migrations, validate_target

    validate_target(os.environ)
    profile = PROFILES[args.profile]

    from app.database import models as _models  # noqa: F401
    from app.database.seed_demo import seed_connection
    from app.database.seed_synthetic_journeys import seed as seed_journey
    from app.database.seeding.accounts import load_accounts
    from app.database.seeding.assets import planned_assets
    from app.database.seeding.identities import seed_identities
    from app.database.seeding.ownership import SeedOwnership
    from app.database.seeding.validation import verify_profile
    from app.database.seeding.workflows import seed_catalogue, seed_supplemental_journey
    from app.database.session import engine
    from app.modules.documents import storage

    storage_root = Path(os.environ["PRIVATE_UPLOAD_DIR"]).expanduser().resolve()
    target = _database_target(engine, storage_root)
    tracker = SeedOwnership(storage_root, profile.name, target)
    if tracker.profile_data() and tracker.metadata.get("test_accounts") != test_manifest:
        raise ValueError("Account bindings differ from this profile; use a fresh database/storage")
    started = timer.monotonic()
    created_files: list[Path] = []
    asset_plan: dict[str, object] = {}
    ownership_written = False
    temporary_storage: tempfile.TemporaryDirectory | None = None
    original_private_upload_dir = None

    patient_uids: list[str] | None = None
    doctor_uids: list[str] | None = None
    account_map = None
    try:
        if args.account_map:
            account_map = load_accounts(args.account_map)
            if args.patient_account not in account_map or args.doctor_account not in account_map:
                raise ValueError("Selected patient and doctor names must exist in the account map")
            patient_entry = account_map[args.patient_account]
            doctor_entry = account_map[args.doctor_account]
            if patient_entry["role"] != "patient" or doctor_entry["role"] != "doctor":
                raise ValueError("Selected account names must map to patient and doctor roles")
            if patient_entry["firebase_uid"] == doctor_entry["firebase_uid"]:
                raise ValueError("Patient and doctor must be different Firebase identities")

        async with engine.connect() as connection:
            await require_migrations(connection, Path("alembic.ini"))
            await connection.rollback()

            if args.verify:
                profile_data = tracker.profile_data()
                if profile_data is None or not tracker.metadata.get("account_uids"):
                    raise RuntimeError(
                        "No local ownership record exists for this profile; apply it first"
                    )
                if args.calendar_days is not None and (
                    not tracker.metadata.get("uat_calendar")
                    or args.calendar_days
                    != tracker.metadata.get("calendar_days", DEFAULT_UAT_CALENDAR_DAYS)
                ):
                    raise ValueError(
                        "UAT calendar duration differs from the existing profile; "
                        "use the recorded --calendar-days value"
                    )
                checks = await verify_profile(
                    connection,
                    profile,
                    tracker.metadata["account_uids"],
                    storage_root,
                )
                if tracker.metadata.get("uat_calendar"):
                    from app.database.seeding.calendar import verify_uat_calendar

                    checks.extend(
                        await verify_uat_calendar(
                            connection,
                            profile,
                            tracker.metadata["account_uids"]["patient"],
                            date.fromisoformat(tracker.metadata["reference_date"]),
                            calendar_days=tracker.metadata.get(
                                "calendar_days", DEFAULT_UAT_CALENDAR_DAYS
                            ),
                        )
                    )
                elif args.uat_calendar:
                    raise ValueError("This profile was not created with --uat-calendar")
                if test_manifest:
                    from app.database.seeding.test_accounts import verify_test_accounts

                    checks.extend(await verify_test_accounts(connection, profile.name))
                tracked_rows = await tracker.verify_rows(connection)
                tracked_files = tracker.inspect_files()
                rows_by_table: dict[str, list[dict[str, str]]] = {}
                for entry in tracked_rows:
                    rows_by_table.setdefault(entry["table"], []).append(entry)
                checks.extend(
                    {
                        "name": f"owned rows {table_name}",
                        "expected": len(entries),
                        "actual": sum(entry["status"] == "valid" for entry in entries),
                        "passed": all(entry["status"] == "valid" for entry in entries),
                    }
                    for table_name, entries in sorted(rows_by_table.items())
                )
                checks.append(
                    {
                        "name": "owned private files",
                        "expected": len(tracked_files),
                        "actual": sum(entry["status"] == "valid" for entry in tracked_files),
                        "passed": all(entry["status"] == "valid" for entry in tracked_files),
                    }
                )
                passed = all(item["passed"] for item in checks)
                summary = {
                    "profile": profile.name,
                    "seed_version": profile_data["seed_version"],
                    "reference_date": profile_data.get("metadata", {}).get("reference_date"),
                    "created_records": 0,
                    "existing_records": len(tracked_rows),
                    "skipped_records": 0,
                    "failed_records": sum(entry["status"] != "valid" for entry in tracked_rows),
                    "generated_files": 0,
                    "verification": {
                        "passed": passed,
                        "check_count": len(checks),
                        "failed_checks": sum(not item["passed"] for item in checks),
                    },
                    "duration_seconds": round(timer.monotonic() - started, 3),
                    "checks": checks,
                    "passed": passed,
                }
                if args.verbose:
                    summary["owned_rows_by_table"] = {
                        table_name: len(entries)
                        for table_name, entries in sorted(rows_by_table.items())
                    }
                _print(summary, args.json)
                return 0 if summary["passed"] else 1

            profile_data = tracker.profile_data()
            if profile_data and (args.apply or args.dry_run):
                if bool(tracker.metadata.get("uat_calendar")) != args.uat_calendar:
                    raise ValueError(
                        "UAT calendar mode differs from the existing profile; use a fresh database "
                        "and private storage directory"
                    )
                if (
                    args.uat_calendar
                    and tracker.metadata.get("reference_date") != args.reference_date.isoformat()
                ):
                    raise ValueError(
                        "UAT calendar reference date differs from the existing profile; "
                        "use a fresh database and private storage directory"
                    )
                if (
                    args.uat_calendar
                    and tracker.metadata.get("calendar_days", DEFAULT_UAT_CALENDAR_DAYS)
                    != calendar_days
                ):
                    raise ValueError(
                        "UAT calendar duration differs from the existing profile; "
                        "use a fresh database and private storage directory"
                    )
            if args.reset:
                if profile_data is None:
                    _print(
                        {"profile": profile.name, "reset_preview": "no owned data found"}, args.json
                    )
                    return 0
                row_checks = await tracker.verify_rows(connection)
                changed_rows = [entry for entry in row_checks if entry["status"] == "modified"]
                file_checks = tracker.inspect_files()
                changed_files = [entry for entry in file_checks if entry["status"] == "modified"]
                if changed_rows or changed_files:
                    raise RuntimeError("Reset stopped because manifest-owned data was modified")
                table_counts: dict[str, int] = {}
                for record in profile_data.get("records", []):
                    table_counts[record["table"]] = table_counts.get(record["table"], 0) + 1
                preview = {
                    "profile": profile.name,
                    "seed_version": profile_data["seed_version"],
                    "reference_date": profile_data.get("metadata", {}).get("reference_date"),
                    "created_records": 0,
                    "existing_records": len(profile_data.get("records", [])),
                    "skipped_records": 0,
                    "failed_records": 0,
                    "generated_files": len(profile_data.get("files", [])),
                    "verification": None,
                    "duration_seconds": round(timer.monotonic() - started, 3),
                    "owned_rows": table_counts,
                    "owned_files": len(profile_data.get("files", [])),
                    "append_only_rows": tracker.append_only_rows(),
                    "fully_resettable": not tracker.append_only_rows(),
                    "execution": "confirmed" if args.confirm_reset else "preview only",
                }
                if not args.confirm_reset:
                    await connection.rollback()
                    _print(preview, args.json)
                    return 0
                immutable_rows = tracker.append_only_rows()
                if immutable_rows:
                    await connection.rollback()
                    raise RuntimeError(
                        "Reset refused before deleting data because this profile owns "
                        f"append-only history rows: {immutable_rows}. The database contract "
                        "forbids deleting these rows; use a newly created disposable local "
                        "database to obtain a completely clean dataset"
                    )
                await connection.rollback()
                transaction = await connection.begin()
                await _lock_seed_transaction(connection)
                row_checks = await tracker.verify_rows(connection)
                if any(entry["status"] == "modified" for entry in row_checks):
                    await transaction.rollback()
                    raise RuntimeError("Reset stopped because a manifest-owned row changed")
                deleted_rows = await tracker.delete_owned_rows(connection)
                await transaction.commit()
                file_checks = tracker.inspect_files()
                if any(entry["status"] == "modified" for entry in file_checks):
                    raise RuntimeError(
                        "Database rows reset, but a seed file changed during cleanup"
                    )
                for entry in file_checks:
                    if entry["status"] == "valid":
                        await storage.delete(entry["key"])
                tracker.clear_profile()
                preview["deleted_rows"] = deleted_rows
                preview["deleted_files"] = sum(entry["status"] == "valid" for entry in file_checks)
                _print(preview, args.json)
                return 0

            await connection.rollback()
            transaction = await connection.begin()
            await _lock_seed_transaction(connection)
            if test_manifest and not tracker.profile_data():
                from sqlalchemy import func, select

                from app.database.base import Base

                users = Base.metadata.tables["users"]
                if await connection.scalar(select(func.count()).select_from(users)):
                    raise ValueError(
                        "Shared account setup requires a fresh migrated database and storage; "
                        "existing users will not be rebound"
                    )
            if args.apply or args.dry_run:
                _ensure_seed_storage(storage_root, tracker)
                asset_plan = planned_assets(profile)
                if args.apply:
                    created_files = _write_reserved_files(storage, asset_plan)
                else:
                    _validate_existing_assets(storage_root, asset_plan)
                    temporary_storage = tempfile.TemporaryDirectory(prefix="medilink-seed-dry-run-")
                    original_private_upload_dir = storage.settings.private_upload_dir
                    storage.settings.private_upload_dir = temporary_storage.name
                    created_files = _write_reserved_files(storage, asset_plan)
                for path in created_files:
                    tracker.record_file(
                        path.name,
                        hashlib.sha256(path.read_bytes()).hexdigest(),
                    )
            try:
                await seed_connection(connection, tracker=tracker)
                accounts = await seed_identities(connection, profile, tracker=tracker)
                medicine_ids = await seed_catalogue(connection, profile, tracker=tracker)
                patient_uids = accounts["patient"][: profile.patient_count]
                doctor_uids = accounts["doctor"][: profile.doctor_count]
                if account_map is not None:
                    patient_uids[0] = account_map[args.patient_account]["firebase_uid"]
                    doctor_uids[0] = account_map[args.doctor_account]["firebase_uid"]
                if (
                    len(patient_uids) != profile.patient_count
                    or len(doctor_uids) != profile.doctor_count
                ):
                    raise RuntimeError("Profile identity counts do not match configured targets")

                for index, patient_uid in enumerate(patient_uids):
                    scenario = f"{profile.name}:{index:04d}"
                    doctor_uid = doctor_uids[index % len(doctor_uids)]
                    reference = datetime.combine(args.reference_date, time(12), tzinfo=UTC)
                    reference -= timedelta(days=index % 365)
                    await seed_journey(
                        connection,
                        reference,
                        patient_uid,
                        doctor_uid,
                        scenario=scenario,
                        tracker=tracker,
                    )
                    await seed_supplemental_journey(
                        connection,
                        profile,
                        scenario,
                        patient_uid,
                        doctor_uid,
                        reference,
                        medicine_ids,
                        tracker=tracker,
                        calendar_reference=args.reference_date if args.uat_calendar else None,
                        calendar_days=calendar_days or DEFAULT_UAT_CALENDAR_DAYS,
                    )
                if test_manifest:
                    from app.database.seeding.test_accounts import seed_test_applications

                    await seed_test_applications(connection, profile.name, reference, tracker)
                tracker.set_metadata(
                    {
                        "reference_date": args.reference_date.isoformat(),
                        "uat_calendar": args.uat_calendar,
                        "calendar_days": calendar_days,
                        "test_accounts": test_manifest,
                        "account_uids": {
                            role: [
                                account_map[args.patient_account]["firebase_uid"]
                                if role == "patient" and index == 0 and account_map
                                else account_map[args.doctor_account]["firebase_uid"]
                                if role == "doctor" and index == 0 and account_map
                                else uid
                                for index, uid in enumerate(
                                    accounts[role][: getattr(profile, f"{role}_count")]
                                )
                            ]
                            for role in accounts
                        },
                    }
                )
                if test_manifest:
                    from app.database.seeding.test_accounts import verify_test_accounts

                    test_checks = await verify_test_accounts(connection, profile.name)
                else:
                    test_checks = []
                verification_root = Path(storage.settings.private_upload_dir).expanduser().resolve()
                verification_checks = await verify_profile(
                    connection,
                    profile,
                    tracker.metadata["account_uids"],
                    verification_root,
                )
                verification_checks.extend(test_checks)
                if args.uat_calendar:
                    from app.database.seeding.calendar import verify_uat_calendar

                    verification_checks.extend(
                        await verify_uat_calendar(
                            connection,
                            profile,
                            tracker.metadata["account_uids"]["patient"],
                            args.reference_date,
                            calendar_days=calendar_days or DEFAULT_UAT_CALENDAR_DAYS,
                        )
                    )
                verification = {
                    "passed": all(item["passed"] for item in verification_checks),
                    "check_count": len(verification_checks),
                    "failed_checks": sum(not item["passed"] for item in verification_checks),
                }
                if not verification["passed"]:
                    raise RuntimeError("Seed-generated profile failed integrity verification")

                if args.dry_run:
                    await transaction.rollback()
                    _remove_created_files(storage, created_files)
                    result = {
                        "profile": profile.name,
                        "seed_version": SEED_VERSION,
                        "reference_date": args.reference_date.isoformat(),
                        "created_records": 0,
                        "existing_records": tracker.existing_now,
                        "skipped_records": 0,
                        "failed_records": 0,
                        "would_create_records": tracker.created_now,
                        "generated_files": 0,
                        "verification": verification,
                        "would_create_rows": tracker.created_now,
                        "existing_rows": tracker.existing_now,
                        "files_written": 0,
                        "duration_seconds": round(timer.monotonic() - started, 3),
                        "result": "rolled back; no persistent seed writes",
                    }
                    if args.verbose:
                        result["would_create_rows_by_table"] = {
                            table_name: sum(
                                1
                                for record in tracker.records.values()
                                if record["table"] == table_name
                            )
                            for table_name in sorted(
                                {record["table"] for record in tracker.records.values()}
                            )
                        }
                    _print(result, args.json)
                    return 0

                tracker.write()
                ownership_written = True
                await transaction.commit()
                ownership_written = False
                result = {
                    "profile": profile.name,
                    "seed_version": SEED_VERSION,
                    "reference_date": args.reference_date.isoformat(),
                    "created_records": tracker.created_now,
                    "existing_records": tracker.existing_now,
                    "skipped_records": 0,
                    "failed_records": 0,
                    "generated_files": len(created_files),
                    "existing_files": len(asset_plan) - len(created_files),
                    "verification": verification,
                    "created_rows": tracker.created_now,
                    "existing_rows": tracker.existing_now,
                    "duration_seconds": round(timer.monotonic() - started, 3),
                    "result": "applied",
                }
                if args.verbose:
                    result["owned_rows_by_table"] = {
                        table_name: sum(
                            1
                            for record in tracker.records.values()
                            if record["table"] == table_name
                        )
                        for table_name in sorted(
                            {record["table"] for record in tracker.records.values()}
                        )
                    }
                _print(result, args.json)
            except BaseException:
                if transaction.is_active:
                    await transaction.rollback()
                _remove_created_files(storage, created_files)
                if ownership_written:
                    tracker.restore_previous_state()
                raise
    finally:
        if original_private_upload_dir is not None:
            storage.settings.private_upload_dir = original_private_upload_dir
        if temporary_storage is not None:
            temporary_storage.cleanup()
        await engine.dispose()
    return 0


def main() -> None:
    parser = _parser()
    args = parser.parse_args()
    started = timer.monotonic()
    try:
        _load_local_environment()
        raise SystemExit(asyncio.run(_run(args)))
    except Exception as exc:
        if args.json:
            print(
                json.dumps(
                    {
                        "profile": args.profile,
                        "seed_version": SEED_VERSION,
                        "reference_date": args.reference_date.isoformat(),
                        "created_records": 0,
                        "existing_records": 0,
                        "skipped_records": 0,
                        "failed_records": 1,
                        "generated_files": 0,
                        "verification": {"passed": False, "error": str(exc)}
                        if args.verify
                        else None,
                        "duration_seconds": round(timer.monotonic() - started, 3),
                        "result": "failed",
                        "error": str(exc),
                    },
                    sort_keys=True,
                    indent=2,
                )
            )
        print(f"Seed failed: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
