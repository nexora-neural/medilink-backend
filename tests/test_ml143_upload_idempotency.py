"""ML-143 correction document upload retry regression tests."""

import io
import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

from fastapi import UploadFile

from app.modules.documents import service
from app.modules.documents.enum import DocumentStatus
from app.modules.documents.errors import DocumentError


class CorrectionUploadRetryTests(unittest.IsolatedAsyncioTestCase):
    async def exercise_retry(self, lab: bool, key_value=None) -> None:
        patient = uuid4()
        actor = SimpleNamespace(
            id=uuid4() if lab else patient,
            status="active",
        )
        original_id = uuid4() if lab else None
        original = SimpleNamespace(
            id=original_id,
            status=DocumentStatus.ACTIVE,
            document_type="report",
            owner_user_id=patient,
        )

        records = {}
        db = MagicMock()
        db.scalar = AsyncMock(return_value=patient)
        db.execute = AsyncMock()
        db.flush = AsyncMock()
        db.refresh = AsyncMock()
        db.rollback = AsyncMock()

        # Represents documents visible after a successful server commit.
        pending = []

        def add(row):
            pending.append(row)

        async def commit():
            for row in pending:
                records[row.id] = row
            pending.clear()

        db.add.side_effect = add
        db.commit = AsyncMock(side_effect=commit)

        async def lookup(_db, document_id, **_kwargs):
            if lab and document_id == original_id:
                return original
            return records.get(document_id)

        async def save(_upload):
            return ("a" * 32, 3, "b" * 64)

        key = key_value if key_value is not None else uuid4()

        async def upload(content=b"pdf"):
            file = UploadFile(
                filename="synthetic.pdf",
                file=io.BytesIO(content),
            )
            try:
                return await service.upload_document(
                    db,
                    actor,
                    file,
                    "application/pdf",
                    "report",
                    "ml143-test",
                    patient_id=patient,
                    supersedes_id=original_id,
                    stage_for_report=lab,
                    idempotency_key=key,
                )
            finally:
                await file.close()

        with ExitStack() as stack:
            stack.enter_context(
                patch.object(service, "_has_role", AsyncMock(return_value=True))
            )
            membership = stack.enter_context(
                patch.object(service, "_lab_allowed", AsyncMock())
            )
            stack.enter_context(
                patch.object(service, "_audit", AsyncMock())
            )
            stack.enter_context(
                patch.object(
                    service.repository,
                    "document_by_id",
                    AsyncMock(side_effect=lookup),
                )
            )
            stack.enter_context(
                patch.object(
                    service.repository,
                    "report_for_document",
                    AsyncMock(return_value=SimpleNamespace(id=uuid4())),
                )
            )
            storage_save = stack.enter_context(
                patch.object(
                    service.storage,
                    "save",
                    AsyncMock(side_effect=save),
                )
            )

            # Server committed; client did not receive this response.
            first = await upload()

            # Client retries without knowing the first document ID.
            retry = await upload()

            self.assertEqual(first.id, retry.id)
            self.assertEqual(len(records), 1)
            storage_save.assert_awaited_once()
            db.commit.assert_awaited_once()

            # Same key with another file must not create a new document.
            with self.assertRaises(DocumentError) as error:
                await upload(b"different-file")
            self.assertEqual(error.exception.status_code, 409)
            self.assertEqual(len(records), 1)
            storage_save.assert_awaited_once()

            if lab:
                self.assertEqual(membership.await_count, 3)

    async def test_patient_lost_upload_response_retry(self):
        await self.exercise_retry(lab=False)

    async def test_lab_lost_upload_response_retry(self):
        await self.exercise_retry(lab=True)

    async def test_patient_uuid_header_string_preserves_report_replay(self):
        await self.exercise_retry(lab=False, key_value=str(uuid4()))

    async def test_laboratory_uuid_header_string_preserves_report_replay(self):
        await self.exercise_retry(lab=True, key_value=str(uuid4()))

    async def test_non_uuid_key_is_rejected_for_reports(self):
        with self.assertRaises(DocumentError) as error:
            await self.exercise_retry(lab=False, key_value="prescription-retry-key")
        self.assertEqual(error.exception.status_code, 422)
