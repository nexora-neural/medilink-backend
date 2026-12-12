"""Opt-in ML-192 API integration against two disposable PostgreSQL databases.

The source must be migrated and empty; the restore target must be empty. The
test leaves synthetic rows in the source and restored target and never drops
databases or project data.
"""

import asyncio
import hashlib
import os
import subprocess
import tempfile
from datetime import date
from pathlib import Path
from unittest.mock import patch
from uuid import UUID, uuid4

import asyncpg
import pytest
from cryptography.exceptions import InvalidTag
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import settings
from app.database.session import DB_URL, async_session, engine, get_session
from app.main import app
from app.modules.audit.models import AuditEvent, BackupRun
from app.modules.identity.auth import get_current_user
from app.modules.identity.models import User
from app.modules.identity.request_limits import require_authenticated_rate_limit
from app.modules.operations.backup_crypto import read_key
from app.modules.operations.backup_restore import prepare_restore
from app.modules.operations.backup_runner import lock_engine, run_backup
from app.modules.operations.service import record_restore_check


@pytest.mark.skipif(
    os.environ.get("ML192_LIVE_RESTORE_TEST") != "1",
    reason="requires explicitly designated disposable PostgreSQL databases",
)
def test_restored_private_file_permissions_and_operations_evidence():
    source = os.environ["DB_NAME"]
    target = os.environ["ML192_RESTORE_TEST_DATABASE"]
    assert source.startswith("ml192_test_") and target.startswith("ml192_test_")
    assert source != target
    assert os.environ["DB_HOST"].startswith("/private/tmp")
    connection_args = {
        "host": os.environ["DB_HOST"],
        "port": int(os.environ["DB_PORT"]),
        "user": os.environ["DB_USER"],
    }
    if os.environ.get("DB_PASSWORD"):
        connection_args["password"] = os.environ["DB_PASSWORD"]

    patient_id, wrong_patient_id, doctor_id, admin_id = uuid4(), uuid4(), uuid4(), uuid4()
    document_id, storage_key = uuid4(), uuid4().hex
    doctor_reference = f"ml192-{uuid4()}"
    contents = b"synthetic ML-192 restored private report"

    organization_id = uuid4()

    async def prepare_databases():
        source_conn = await asyncpg.connect(database=source, **connection_args)
        target_conn = await asyncpg.connect(database=target, **connection_args)
        try:
            assert await source_conn.fetchval("SELECT count(*) FROM users") == 0
            assert (
                await target_conn.fetchval(
                    "SELECT count(*) FROM information_schema.tables WHERE table_schema = 'public'"
                )
                == 0
            )
            for code, label in (
                ("patient", "Patient"),
                ("doctor", "Doctor"),
                ("super_admin", "Super Admin"),
            ):
                await source_conn.execute(
                    "INSERT INTO roles (code, label) VALUES ($1, $2) ON CONFLICT (code) DO NOTHING",
                    code,
                    label,
                )
            patient_role_id = await source_conn.fetchval(
                "SELECT id FROM roles WHERE code = 'patient'"
            )
            doctor_role_id = await source_conn.fetchval(
                "SELECT id FROM roles WHERE code = 'doctor'"
            )
            admin_role_id = await source_conn.fetchval(
                "SELECT id FROM roles WHERE code = 'super_admin'"
            )
            for user_id, name in (
                (patient_id, "ML-192 synthetic owner"),
                (wrong_patient_id, "ML-192 synthetic other patient"),
                (doctor_id, "ML-192 synthetic doctor"),
                (admin_id, "ML-192 synthetic operations admin"),
            ):
                await source_conn.execute(
                    "INSERT INTO users (id, firebase_uid, display_name, status) "
                    "VALUES ($1, $2, $3, 'active')",
                    user_id,
                    f"ml192-{user_id}",
                    name,
                )
            for user_id in (patient_id, wrong_patient_id):
                await source_conn.execute(
                    "INSERT INTO patient_profiles (user_id, date_of_birth, sex) "
                    "VALUES ($1, $2, 'female')",
                    user_id,
                    date(1990, 1, 1),
                )
            for user_id in (patient_id, wrong_patient_id):
                await source_conn.execute(
                    "INSERT INTO user_roles (user_id, role_id) VALUES ($1, $2)",
                    user_id,
                    patient_role_id,
                )
            await source_conn.execute(
                "INSERT INTO professional_profiles "
                "(user_id, role, doctor_reference, verification_status) "
                "VALUES ($1, 'doctor', $2, 'approved')",
                doctor_id,
                doctor_reference,
            )
            await source_conn.execute(
                "INSERT INTO user_roles (user_id, role_id) VALUES ($1, $2)",
                doctor_id,
                doctor_role_id,
            )
            await source_conn.execute(
                "INSERT INTO user_roles (user_id, role_id) VALUES ($1, $2)",
                admin_id,
                admin_role_id,
            )
            await source_conn.execute(
                "INSERT INTO organizations (id, name, type, status) "
                "VALUES ($1, 'ML-192 synthetic clinic', 'clinic', 'active')",
                organization_id,
            )
            await source_conn.execute(
                "INSERT INTO organization_memberships "
                "(organization_id, user_id, role, status) "
                "VALUES ($1, $2, 'doctor', 'approved')",
                organization_id,
                doctor_id,
            )
            await source_conn.execute(
                "INSERT INTO documents (id, owner_user_id, patient_user_id, uploaded_by, "
                "source, document_type, original_filename, storage_key, media_type, "
                "byte_size, sha256) "
                "VALUES ($1, $2, $2, $2, 'patient', 'report', 'synthetic-report.pdf', "
                "$3, 'application/pdf', $4, $5)",
                document_id,
                patient_id,
                storage_key,
                len(contents),
                hashlib.sha256(contents).hexdigest(),
            )
            await source_conn.execute(
                "INSERT INTO reports "
                "(id, patient_user_id, document_id, report_type, source, uploaded_by) "
                "VALUES ($1, $2, $3, 'synthetic_report', 'patient', $2)",
                uuid4(),
                patient_id,
                document_id,
            )
        finally:
            await source_conn.close()
            await target_conn.close()

    asyncio.run(prepare_databases())

    async def verify_access_is_revoked_before_backup():
        state = {"actor_id": patient_id}

        async def session_override():
            async with async_session() as session:
                yield session

        async def actor_override():
            async with async_session() as session:
                return await session.get(User, state["actor_id"])

        previous_overrides = app.dependency_overrides.copy()
        app.dependency_overrides.update(
            {
                get_session: session_override,
                get_current_user: actor_override,
                require_authenticated_rate_limit: lambda: None,
            }
        )
        try:
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                created = await client.post(
                    "/api/v1/access-grants",
                    json={
                        "doctor_reference": doctor_reference,
                        "organization_id": str(organization_id),
                        "categories": ["reports"],
                        "duration_hours": 24,
                        "allow_consultation": False,
                    },
                )
                assert created.status_code == 201, created.text
                grant = created.json()["grant"]
                grant_id = UUID(grant["id"])
                assert grant["status"] == "active"

                state["actor_id"] = doctor_id
                active_doctor = await client.get(f"/api/v1/documents/{document_id}/content")
                assert active_doctor.status_code == 200
                assert active_doctor.content == contents

                state["actor_id"] = patient_id
                revoked = await client.post(
                    f"/api/v1/access-grants/{grant_id}/revoke",
                    json={"reason": "ML-192 restore access-revocation test"},
                )
                assert revoked.status_code == 201, revoked.text
                assert revoked.json()["grant"]["status"] == "revoked"
                assert revoked.json()["grant"]["revoked_at"] is not None
        finally:
            app.dependency_overrides.clear()
            app.dependency_overrides.update(previous_overrides)
            await engine.dispose()

    with tempfile.TemporaryDirectory(prefix="ml192-restore-", dir="/private/tmp") as directory:
        root = Path(directory)
        storage, backups, restore_parent = root / "storage", root / "backups", root / "restore"
        for path in (storage, backups, restore_parent):
            path.mkdir(mode=0o700)
        (storage / storage_key).write_bytes(contents)
        key_path = root / "backup.key"
        key_path.write_bytes(os.urandom(32))
        key_path.chmod(0o600)

        with patch.object(settings, "private_upload_dir", str(storage)):
            asyncio.run(verify_access_is_revoked_before_backup())

            async def create_and_check_backup():
                try:
                    assert await run_backup(backups, key_path)
                    async with async_session() as session:
                        record = (
                            await session.scalars(
                                select(BackupRun).order_by(BackupRun.started_at.desc())
                            )
                        ).first()
                        assert record is not None
                        assert record.status == "succeeded"
                        assert record.database_included is True
                        assert record.files_included is True
                        assert record.restore_check_status == "not_run"
                        return record.id
                finally:
                    await engine.dispose()
                    await lock_engine.dispose()

            backup_id = asyncio.run(create_and_check_backup())
            (archive,) = backups.glob("*.mlbackup")
            assert UUID(archive.stem.removeprefix("backup-")) == backup_id
            with pytest.raises((InvalidTag, ValueError)):
                prepare_restore(archive, os.urandom(32), restore_parent)
            assert not list(restore_parent.glob("medilink-restore-*"))

            stage = prepare_restore(archive, read_key(key_path), restore_parent)
            restore_env = {
                "PATH": os.environ.get("PATH", os.defpath),
                "PGHOST": connection_args["host"],
                "PGPORT": str(connection_args["port"]),
                "PGUSER": connection_args["user"],
            }
            if connection_args.get("password"):
                restore_env["PGPASSWORD"] = connection_args["password"]
            subprocess.run(
                [
                    "pg_restore",
                    "--exit-on-error",
                    "--no-owner",
                    "--no-privileges",
                    "--dbname",
                    target,
                    str(stage / "database.dump"),
                ],
                env=restore_env,
                check=True,
                timeout=60,
            )

            target_engine = create_async_engine(
                DB_URL.set(database=target), poolclass=NullPool, hide_parameters=True
            )
            target_sessions = async_sessionmaker(target_engine, expire_on_commit=False)
            state = {"sessions": target_sessions, "actor_id": patient_id}

            async def session_override():
                async with state["sessions"]() as session:
                    yield session

            async def actor_override():
                async with state["sessions"]() as session:
                    return await session.get(User, state["actor_id"])

            previous_overrides = app.dependency_overrides.copy()
            app.dependency_overrides.update(
                {
                    get_session: session_override,
                    get_current_user: actor_override,
                    require_authenticated_rate_limit: lambda: None,
                }
            )
            try:
                with patch.object(settings, "private_upload_dir", str(stage / "files")):

                    async def exercise_api():
                        try:
                            async with AsyncClient(
                                transport=ASGITransport(app=app), base_url="http://test"
                            ) as client:
                                permitted = await client.get(
                                    f"/api/v1/documents/{document_id}/content"
                                )
                                assert permitted.status_code == 200
                                assert permitted.content == contents
                                assert permitted.headers["cache-control"] == "no-store"

                                state["actor_id"] = doctor_id
                                revoked_doctor = await client.get(
                                    f"/api/v1/documents/{document_id}/content"
                                )
                                assert revoked_doctor.status_code == 404

                                state["actor_id"] = wrong_patient_id
                                wrong_patient = await client.get(
                                    f"/api/v1/documents/{document_id}/content"
                                )
                                assert wrong_patient.status_code == 404

                                state["actor_id"] = patient_id
                                guessed_document = await client.get(
                                    f"/api/v1/documents/{uuid4()}/content"
                                )
                                guessed_storage_key = await client.get(
                                    f"/api/v1/documents/{storage_key}/content"
                                )
                                assert guessed_document.status_code == 404
                                assert guessed_storage_key.status_code == 404
                        finally:
                            await target_engine.dispose()

                    asyncio.run(exercise_api())
            finally:
                app.dependency_overrides.clear()
                app.dependency_overrides.update(previous_overrides)

            async def check_restored_grant_state():
                connection = await asyncpg.connect(database=target, **connection_args)
                try:
                    grant = await connection.fetchrow(
                        "SELECT status, revoked_at FROM access_grants WHERE patient_user_id = $1 "
                        "AND professional_user_id = $2",
                        patient_id,
                        doctor_id,
                    )
                    assert grant is not None
                    assert grant["status"] == "revoked"
                    assert grant["revoked_at"] is not None
                finally:
                    await connection.close()

            asyncio.run(check_restored_grant_state())

            async def record_verified_restore():
                async with async_session() as session:
                    result = await record_restore_check(
                        session, backup_id, "passed", f"ml192-restore-check-{uuid4().hex}"
                    )
                    assert result.restore_check_status == "passed"
                    assert result.restore_checked_at is not None
                async with async_session() as session:
                    event = await session.scalar(
                        select(AuditEvent).where(
                            AuditEvent.action == "backup.restore_check",
                            AuditEvent.target_id == backup_id,
                        )
                    )
                    assert event is not None and event.outcome == "success"
                await engine.dispose()

            asyncio.run(record_verified_restore())

            state["sessions"] = async_session
            state["actor_id"] = admin_id
            app.dependency_overrides.update(
                {
                    get_session: session_override,
                    get_current_user: actor_override,
                    require_authenticated_rate_limit: lambda: None,
                }
            )
            try:

                async def check_operations_view():
                    async with AsyncClient(
                        transport=ASGITransport(app=app), base_url="http://test"
                    ) as client:
                        response = await client.get("/api/v1/admin/backups")
                    assert response.status_code == 200
                    item = next(
                        item for item in response.json()["items"] if item["id"] == str(backup_id)
                    )
                    assert item["status"] == "succeeded"
                    assert item["database_included"] is True
                    assert item["files_included"] is True
                    assert item["restore_check_status"] == "passed"
                    assert item["restore_checked_at"] is not None
                    await engine.dispose()

                asyncio.run(check_operations_view())
            finally:
                app.dependency_overrides.clear()
                app.dependency_overrides.update(previous_overrides)
