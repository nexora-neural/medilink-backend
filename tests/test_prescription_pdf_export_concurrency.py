"""PostgreSQL row-lock test for consistent prescription PDF projections."""

import asyncio
import os
from datetime import UTC, date, datetime, timedelta
from unittest import IsolatedAsyncioTestCase, skipUnless
from urllib.parse import urlsplit
from uuid import uuid4

from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.modules.identity.models import Role, User, UserRole
from app.modules.prescriptions import repository
from app.modules.prescriptions.core_models import Prescription, PrescriptionItem
from app.modules.profiles.models import PatientProfile

URL = os.getenv("ML171_CONCURRENCY_TEST_DATABASE_URL")
EXPECTED_DATABASE = "medilink_ml171_concurrency_test"


@skipUnless(
    URL,
    "Set ML171_CONCURRENCY_TEST_DATABASE_URL to a separate local PostgreSQL test database",
)
class PrescriptionPdfExportConcurrencyTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        parsed = urlsplit(URL)
        if parsed.scheme not in {"postgresql+asyncpg", "postgresql"}:
            raise RuntimeError("ML171_CONCURRENCY_TEST_DATABASE_URL must use PostgreSQL.")
        if parsed.hostname not in {"localhost", "127.0.0.1", "::1"}:
            raise RuntimeError(
                "ML171_CONCURRENCY_TEST_DATABASE_URL must point to local PostgreSQL."
            )
        if parsed.path.removeprefix("/") != EXPECTED_DATABASE:
            raise RuntimeError(
                f"Refusing to run ML-171 concurrency tests outside {EXPECTED_DATABASE}."
            )

        self.engine = create_async_engine(URL, hide_parameters=True)
        self.addAsyncCleanup(self.engine.dispose)
        self.session_factory = async_sessionmaker(self.engine, expire_on_commit=False)
        self.patient_id = None
        self.prescription_id = None
        self.created_role_id = None
        await self.create_synthetic_projection()
        self.addAsyncCleanup(self.cleanup_synthetic_projection)

    async def create_synthetic_projection(self):
        async with self.session_factory() as session:
            current_database = await session.scalar(text("SELECT current_database()"))
            self.assertEqual(current_database, EXPECTED_DATABASE)
            self.assertEqual(
                await session.scalar(text("SELECT version_num FROM alembic_version")),
                ScriptDirectory.from_config(Config("alembic.ini")).get_current_head(),
            )
            role = await session.scalar(select(Role).where(Role.code == "patient"))
            if role is None:
                role = Role(code="patient", label=f"ML-171 concurrency patient {uuid4()}")
                session.add(role)
                await session.flush()
                self.created_role_id = role.id

            patient = User(
                firebase_uid=f"ml171-lock-{uuid4()}",
                display_name="Synthetic ML-171 lock test patient",
                status="active",
            )
            session.add(patient)
            await session.flush()
            self.patient_id = patient.id
            session.add(UserRole(user_id=patient.id, role_id=role.id))
            session.add(
                PatientProfile(
                    user_id=patient.id,
                    date_of_birth=date(1990, 1, 1),
                    sex="female",
                )
            )
            await session.flush()
            now = datetime.now(UTC)
            prescription = Prescription(
                patient_user_id=patient.id,
                source="patient",
                status="active",
                issued_at=now,
                starts_on=date.today(),
                ends_on=date.today() + timedelta(days=7),
                created_by=patient.id,
            )
            session.add(prescription)
            await session.flush()
            self.prescription_id = prescription.id
            session.add(
                PrescriptionItem(
                    prescription_id=prescription.id,
                    medicine_name_snapshot="Synthetic lock test medicine",
                    dose_text="Original synthetic dose",
                    frequency="Once daily",
                    is_prn=False,
                )
            )
            await session.commit()

    async def cleanup_synthetic_projection(self):
        if self.patient_id is None:
            return
        async with self.session_factory() as session:
            await session.execute(
                delete(PrescriptionItem).where(
                    PrescriptionItem.prescription_id == self.prescription_id
                )
            )
            await session.execute(
                delete(Prescription).where(Prescription.id == self.prescription_id)
            )
            await session.execute(
                delete(PatientProfile).where(PatientProfile.user_id == self.patient_id)
            )
            await session.execute(delete(UserRole).where(UserRole.user_id == self.patient_id))
            await session.execute(delete(User).where(User.id == self.patient_id))
            if self.created_role_id is not None:
                await session.execute(delete(Role).where(Role.id == self.created_role_id))
            await session.commit()

    async def test_shared_export_lock_blocks_version_writer_until_projection_is_read(self):
        async with AsyncSession(self.engine, expire_on_commit=False) as reader, AsyncSession(
            self.engine, expire_on_commit=False
        ) as writer:
            reader_pid = await reader.scalar(text("SELECT pg_backend_pid()"))
            writer_pid = await writer.scalar(text("SELECT pg_backend_pid()"))
            locked = await repository.lock_prescription_for_read(reader, self.prescription_id)
            self.assertIsNotNone(locked)

            async def update_current_version():
                prescription = await repository.lock_prescription(writer, self.prescription_id)
                self.assertIsNotNone(prescription)
                item = await writer.scalar(
                    select(PrescriptionItem).where(
                        PrescriptionItem.prescription_id == self.prescription_id
                    )
                )
                item.dose_text = "Updated synthetic dose"
                prescription.version += 1
                await writer.commit()

            write_task = asyncio.create_task(update_current_version())
            blockers = []
            for _ in range(100):
                if write_task.done():
                    break
                async with self.engine.connect() as monitor:
                    blockers = await monitor.scalar(
                        text("SELECT pg_blocking_pids(:pid)"), {"pid": writer_pid}
                    )
                if reader_pid in blockers:
                    break
                await asyncio.sleep(0.02)

            try:
                self.assertIn(reader_pid, blockers)
                current_item = await reader.scalar(
                    select(PrescriptionItem).where(
                        PrescriptionItem.prescription_id == self.prescription_id
                    )
                )
                self.assertEqual(current_item.dose_text, "Original synthetic dose")
                self.assertEqual(locked.version, 1)
                await reader.commit()
                await asyncio.wait_for(write_task, timeout=5)
            finally:
                if write_task.done():
                    await write_task
                else:
                    await reader.rollback()
                    await asyncio.wait_for(write_task, timeout=5)
                await writer.rollback()

        async with self.session_factory() as session:
            prescription = await session.get(Prescription, self.prescription_id)
            item = await session.scalar(
                select(PrescriptionItem).where(
                    PrescriptionItem.prescription_id == self.prescription_id
                )
            )
            self.assertEqual(prescription.version, 2)
            self.assertEqual(item.dose_text, "Updated synthetic dose")
