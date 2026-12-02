"""Real concurrent correction uploads in a disposable PostgreSQL schema.

Set ML143_TEST_DATABASE_URL to an asyncpg URL with CREATE SCHEMA permission.
All fixture rows, tables and enums live in a random schema removed at teardown.
Private files use a temporary directory. No existing application rows are edited.
"""

import asyncio
import hashlib
import os
import tempfile
import unittest
from datetime import UTC, date, datetime, timedelta
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from fastapi import UploadFile
from sqlalchemy import CheckConstraint, DefaultClause, MetaData, func, select, text
from sqlalchemy.dialects.postgresql import ENUM
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.database import models as _models  # noqa: F401
from app.database.base import Base
from app.modules.audit.models import AuditEvent
from app.modules.documents import service, storage
from app.modules.documents.errors import DocumentError
from app.modules.documents.models import Document
from app.modules.identity.models import Role, User, UserRole
from app.modules.laboratory.models import LabUploadRequest, Report, ReportIdentity
from app.modules.organizations.models import Organization, OrganizationMembership
from app.modules.profiles.models import PatientProfile, ProfessionalProfile

URL = os.getenv("ML143_TEST_DATABASE_URL")


def create_tables(connection):
    metadata = MetaData(naming_convention=Base.metadata.naming_convention)
    for table in Base.metadata.sorted_tables:
        table.to_metadata(metadata)

    def local_casts(value):
        for name in ("schedule_status", "dose_status", "dose_response"):
            value = value.replace(f"::public.{name}", f"::{name}")
        return value

    for table in metadata.sorted_tables:
        for column in table.columns:
            if isinstance(column.server_default, DefaultClause):
                column.server_default = DefaultClause(
                    text(local_casts(str(column.server_default.arg)))
                )
            if isinstance(column.type, ENUM) and not column.type.create_type:
                column.type.create(connection, checkfirst=True)
        for constraint in table.constraints:
            if isinstance(constraint, CheckConstraint):
                constraint.sqltext = text(local_casts(str(constraint.sqltext)))
    metadata.create_all(connection)


@unittest.skipUnless(URL, "Set ML143_TEST_DATABASE_URL for concurrency checks")
class CorrectionUploadPostgresTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.schema = "ml143_test_" + uuid4().hex
        self.admin = create_async_engine(URL, hide_parameters=True)
        self.addAsyncCleanup(self.admin.dispose)
        async with self.admin.begin() as connection:
            await connection.execute(text(f'CREATE SCHEMA "{self.schema}"'))
        self.addAsyncCleanup(self.drop_schema)
        self.engine = create_async_engine(
            URL,
            hide_parameters=True,
            connect_args={
                "server_settings": {
                    "search_path": self.schema,
                    "statement_timeout": "15000",
                }
            },
        )
        self.addAsyncCleanup(self.engine.dispose)
        async with self.engine.begin() as connection:
            await connection.run_sync(create_tables)
        self.directory = tempfile.TemporaryDirectory(prefix="ml143-private-")
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        root_patch = patch.object(storage, "_root", return_value=self.root)
        root_patch.start()
        self.addCleanup(root_patch.stop)
        self.patient = await self.user("patient")
        self.lab_user = await self.user("lab_staff")
        async with AsyncSession(self.engine, expire_on_commit=False) as db:
            lab = Organization(name="Synthetic ML143 lab", type="laboratory", status="active")
            db.add(lab)
            await db.flush()
            self.lab_id = lab.id
            db.add(
                OrganizationMembership(
                    user_id=self.lab_user,
                    organization_id=lab.id,
                    role="lab_staff",
                    status="approved",
                )
            )
            request = LabUploadRequest(
                patient_user_id=self.patient,
                laboratory_id=lab.id,
                request_token_hash=hashlib.sha256(uuid4().bytes).hexdigest(),
                status="used",
                expires_at=datetime.now(UTC) - timedelta(days=1),
                used_at=datetime.now(UTC) - timedelta(days=2),
            )
            db.add(request)
            await db.flush()
            identity = ReportIdentity(
                patient_user_id=self.patient,
                laboratory_id=lab.id,
                lab_reference="ML143-CONCURRENT",
                initial_upload_request_id=request.id,
            )
            db.add(identity)
            await db.flush()
            original = UploadFile(filename="original.pdf", file=BytesIO(b"original"))
            try:
                key, size, digest = await storage.save(original)
            finally:
                await original.close()
            document = Document(
                id=uuid4(),
                owner_user_id=self.patient,
                patient_user_id=self.patient,
                uploaded_by=self.lab_user,
                source="lab_staff",
                document_type="report",
                storage_key=key,
                original_filename="original.pdf",
                media_type="application/pdf",
                byte_size=size,
                sha256=digest,
                status="active",
            )
            db.add(document)
            await db.flush()
            self.original_document = document.id
            db.add(
                Report(
                    patient_user_id=self.patient,
                    laboratory_id=lab.id,
                    report_identity_id=identity.id,
                    upload_request_id=request.id,
                    document_id=document.id,
                    report_type="Synthetic FBC",
                    source="lab_staff",
                    uploaded_by=self.lab_user,
                    status="active",
                )
            )
            await db.commit()

    async def drop_schema(self):
        # The identifier is generated here, never supplied by the user.
        assert self.schema.startswith("ml143_test_")
        assert len(self.schema.removeprefix("ml143_test_")) == 32
        async with self.admin.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA "{self.schema}" CASCADE'))

    async def user(self, role_code):
        async with AsyncSession(self.engine, expire_on_commit=False) as db:
            role = Role(code=role_code, label="Synthetic " + role_code)
            user = User(
                firebase_uid="ml143-" + uuid4().hex, display_name="Synthetic ML143", status="active"
            )
            db.add_all([role, user])
            await db.flush()
            db.add(UserRole(user_id=user.id, role_id=role.id))
            if role_code == "patient":
                db.add(PatientProfile(user_id=user.id, date_of_birth=date(2000, 1, 1), sex="male"))
            else:
                db.add(
                    ProfessionalProfile(
                        user_id=user.id, role=role_code, verification_status="approved"
                    )
                )
            await db.commit()
            return user.id

    async def upload(self, db, *, lab, key, content=b"synthetic correction"):
        actor = await db.get(User, self.lab_user if lab else self.patient)
        file = UploadFile(filename="synthetic.pdf", file=BytesIO(content))
        try:
            document = await service.upload_document(
                db,
                actor,
                file,
                "application/pdf",
                "report",
                str(uuid4()),
                patient_id=self.patient,
                supersedes_id=self.original_document if lab else None,
                stage_for_report=lab,
                idempotency_key=key,
            )
            return document.id
        finally:
            await file.close()

    async def concurrent_retry(self, *, lab):
        key = uuid4()
        entered = asyncio.Event()
        release = asyncio.Event()
        actual_save = storage.save
        saves = []

        async def gated_save(file):
            saves.append(file.filename)
            entered.set()
            await release.wait()
            return await actual_save(file)

        before = {path.name for path in self.root.iterdir()}
        async with (
            AsyncSession(self.engine, expire_on_commit=False) as first,
            AsyncSession(self.engine, expire_on_commit=False) as second,
        ):
            second_pid = await second.scalar(text("SELECT pg_backend_pid()"))
            tasks = []
            with patch.object(storage, "save", side_effect=gated_save):
                try:
                    tasks.append(asyncio.create_task(self.upload(first, lab=lab, key=key)))
                    await asyncio.wait_for(entered.wait(), 5)
                    tasks.append(asyncio.create_task(self.upload(second, lab=lab, key=key)))
                    # Prove the second real connection is waiting on a database lock.
                    async with self.admin.connect() as monitor:
                        for _ in range(100):
                            waiting = await monitor.scalar(
                                text(
                                    "SELECT wait_event_type = 'Lock' "
                                    "FROM pg_stat_activity WHERE pid = :pid"
                                ),
                                {"pid": second_pid},
                            )
                            await monitor.rollback()
                            if waiting:
                                break
                            await asyncio.sleep(0.02)
                        else:
                            self.fail("Second upload never waited on the PostgreSQL lock")
                    self.assertEqual(len(saves), 1)
                    release.set()
                    ids = await asyncio.wait_for(asyncio.gather(*tasks), 10)
                finally:
                    release.set()
                    for task in tasks:
                        if not task.done():
                            task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
        self.assertEqual(ids[0], ids[1])
        self.assertEqual(len(saves), 1)
        new_files = {path.name for path in self.root.iterdir()} - before
        self.assertEqual(len(new_files), 1)
        async with AsyncSession(self.engine, expire_on_commit=False) as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(Document)), 2)
            self.assertEqual(
                await db.scalar(
                    select(func.count())
                    .select_from(AuditEvent)
                    .where(
                        AuditEvent.action == "document.upload",
                        AuditEvent.target_id == ids[0],
                    )
                ),
                1,
            )
            # Discard the earlier response and replay through a new transaction.
            self.assertEqual(await self.upload(db, lab=lab, key=key), ids[0])
        self.assertEqual({path.name for path in self.root.iterdir()} - before, new_files)

    async def test_patient_concurrent_upload_and_lost_response_replay(self):
        await self.concurrent_retry(lab=False)

    async def test_original_lab_concurrent_correction_after_request_expiry(self):
        await self.concurrent_retry(lab=True)

    async def test_same_key_with_changed_file_is_rejected(self):
        for lab in (False, True):
            with self.subTest(lab=lab):
                key = uuid4()
                async with AsyncSession(self.engine, expire_on_commit=False) as db:
                    await self.upload(db, lab=lab, key=key)
                before = {path.name for path in self.root.iterdir()}
                async with AsyncSession(self.engine, expire_on_commit=False) as db:
                    with self.assertRaises(DocumentError) as error:
                        await self.upload(db, lab=lab, key=key, content=b"changed file")
                    self.assertEqual(error.exception.status_code, 409)
                self.assertEqual({path.name for path in self.root.iterdir()}, before)

    async def test_replay_rechecks_current_laboratory_membership(self):
        key = uuid4()
        async with AsyncSession(self.engine, expire_on_commit=False) as db:
            await self.upload(db, lab=True, key=key)
        async with AsyncSession(self.engine, expire_on_commit=False) as db:
            membership = await db.scalar(
                select(OrganizationMembership).where(
                    OrganizationMembership.user_id == self.lab_user,
                    OrganizationMembership.organization_id == self.lab_id,
                )
            )
            membership.status = "suspended"
            await db.commit()
        before = {path.name for path in self.root.iterdir()}
        async with AsyncSession(self.engine, expire_on_commit=False) as db:
            with self.assertRaises(DocumentError) as error:
                await self.upload(db, lab=True, key=key)
            self.assertEqual(error.exception.status_code, 403)
        self.assertEqual({path.name for path in self.root.iterdir()}, before)

    async def test_expired_request_does_not_allow_new_upload(self):
        async with AsyncSession(self.engine, expire_on_commit=False) as db:
            request = LabUploadRequest(
                patient_user_id=self.patient,
                laboratory_id=self.lab_id,
                request_token_hash=hashlib.sha256(uuid4().bytes).hexdigest(),
                status="active",
                expires_at=datetime.now(UTC) - timedelta(minutes=1),
            )
            db.add(request)
            await db.commit()
            actor = await db.get(User, self.lab_user)
            file = UploadFile(filename="synthetic.pdf", file=BytesIO(b"synthetic"))
            before = {path.name for path in self.root.iterdir()}
            try:
                with self.assertRaises(DocumentError) as error:
                    await service.upload_document(
                        db,
                        actor,
                        file,
                        "application/pdf",
                        "report",
                        str(uuid4()),
                        patient_id=self.patient,
                        upload_request_id=request.id,
                        stage_for_report=True,
                    )
                self.assertEqual(error.exception.status_code, 403)
                self.assertEqual({path.name for path in self.root.iterdir()}, before)
            finally:
                await file.close()
