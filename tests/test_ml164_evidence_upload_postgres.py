"""Retry safety against actual committed documents and private file storage."""
import asyncio
import io
import os
from datetime import date
from pathlib import Path
from uuid import uuid4

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from PIL import Image
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core import rate_limits
from app.core.config import settings
from app.database.session import get_session
from app.main import app
from app.modules.audit import service as audit_service
from app.modules.audit.models import AuditEvent
from app.modules.documents import service
from app.modules.documents.models import Document
from app.modules.identity.auth import get_current_user, get_verified_identity
from app.modules.identity.models import Role, User, UserRole
from app.modules.profiles.models import PatientProfile

URL = os.getenv("ML164_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(
    not URL, reason="Set ML164_TEST_DATABASE_URL to a disposable migrated DB"
)


def png(color="white"):
    stream = io.BytesIO()
    Image.new("RGB", (2, 2), color).save(stream, format="PNG")
    return stream.getvalue()


@pytest_asyncio.fixture
async def context(tmp_path, monkeypatch):
    engine = create_async_engine(URL)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions() as db:
        role = await db.scalar(select(Role).where(Role.code == "patient"))
        if role is None:
            role = Role(code="patient", label="Patient")
            db.add(role)
            await db.flush()
        users = []
        for _ in range(2):
            user = User(
                firebase_uid=f"ml164-{uuid4()}", display_name="Synthetic ML164", status="active"
            )
            db.add(user)
            await db.flush()
            db.add(PatientProfile(user_id=user.id, date_of_birth=date(1990, 1, 1), sex="female"))
            db.add(UserRole(user_id=user.id, role_id=role.id))
            users.append(user)
        await db.commit()
    monkeypatch.setattr(settings, "private_upload_dir", str(tmp_path))
    monkeypatch.setattr(rate_limits, "engine", engine)
    monkeypatch.setattr(audit_service, "async_session", sessions)

    async def request_session():
        async with sessions() as db:
            yield db

    app.dependency_overrides[get_session] = request_session
    actor = [users[0]]
    app.dependency_overrides[get_current_user] = lambda: actor[0]
    app.dependency_overrides[get_verified_identity] = lambda: {"uid": actor[0].firebase_uid}
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            yield client, sessions, users, actor, tmp_path
    finally:
        app.dependency_overrides.pop(get_session, None)
        app.dependency_overrides.pop(get_current_user, None)
        app.dependency_overrides.pop(get_verified_identity, None)
        await engine.dispose()


async def upload(client, user, key="ml164-same-retry-key", body=None, filename="evidence.png"):
    return await client.post(
        f"/api/v1/patients/{user.id}/documents",
        data={"document_type": "prescription"},
        files={"file": (filename, body or png(), "image/png")},
        headers={"Idempotency-Key": key},
    )


async def counts(sessions, user, folder):
    async with sessions() as db:
        documents = await db.scalar(select(func.count()).select_from(Document).where(
            Document.owner_user_id == user.id))
        audits = await db.scalar(select(func.count()).select_from(AuditEvent).where(
            AuditEvent.actor_user_id == user.id, AuditEvent.action == "document.upload"))
    files = [p for p in Path(folder).iterdir() if len(p.name) == 32 and p.is_file()]
    return documents, audits, len(files)


@pytest.mark.asyncio
async def test_committed_upload_with_lost_response_replays_same_document(context):
    client, sessions, users, _, folder = context
    first = await upload(client, users[0])
    assert first.status_code == 201, first.text
    # The caller loses this response; a new HTTP retry knows only the key and file.
    retry = await upload(client, users[0])
    assert retry.status_code == 201
    assert retry.json() == first.json()
    assert await counts(sessions, users[0], folder) == (1, 1, 1)


@pytest.mark.asyncio
async def test_concurrent_retries_create_one_document_file_and_audit(context):
    client, sessions, users, _, folder = context
    responses = await asyncio.gather(upload(client, users[0]), upload(client, users[0]))
    assert [r.status_code for r in responses] == [201, 201]
    assert responses[0].json()["id"] == responses[1].json()["id"]
    assert await counts(sessions, users[0], folder) == (1, 1, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["bytes", "filename"])
async def test_reused_key_with_different_evidence_is_rejected(context, change):
    client, sessions, users, _, folder = context
    assert (await upload(client, users[0])).status_code == 201
    response = await upload(client, users[0], body=png("black") if change == "bytes" else None,
                            filename="different.png" if change == "filename" else "evidence.png")
    assert response.status_code == 409
    assert response.json()["code"] == "IDEMPOTENCY_CONFLICT"
    assert await counts(sessions, users[0], folder) == (1, 1, 1)


@pytest.mark.asyncio
async def test_replay_rechecks_patient_authorization_and_actor_scope(context):
    client, sessions, users, actor, folder = context
    first = await upload(client, users[0])
    actor[0] = users[1]
    assert (await upload(client, users[0])).status_code == 403
    own = await upload(client, users[1])
    assert own.status_code == 201
    assert own.json()["id"] != first.json()["id"]
    assert await counts(sessions, users[0], folder) == (1, 1, 2)


@pytest.mark.asyncio
async def test_invalid_key_does_not_store_a_file(context):
    client, sessions, users, _, folder = context
    assert (await upload(client, users[0], key="short")).status_code == 422
    assert await counts(sessions, users[0], folder) == (0, 0, 0)


@pytest.mark.asyncio
async def test_failed_transaction_can_retry_without_leftover_file(context, monkeypatch):
    client, sessions, users, _, folder = context
    original = service._audit

    async def fail(*args, **kwargs):
        raise RuntimeError("Synthetic pre-commit failure")

    monkeypatch.setattr(service, "_audit", fail)
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as failing:
        assert (await upload(failing, users[0])).status_code == 500
    assert await counts(sessions, users[0], folder) == (0, 0, 0)
    monkeypatch.setattr(service, "_audit", original)
    assert (await upload(client, users[0])).status_code == 201
    assert await counts(sessions, users[0], folder) == (1, 1, 1)
