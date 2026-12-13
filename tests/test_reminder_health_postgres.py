"""Worker health persistence and HTTP access on a disposable migrated database."""

import asyncio
import os
from datetime import timedelta
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import make_url, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database.session import get_session
from app.main import app
from app.modules.audit.models import JobRun
from app.modules.identity.auth import get_verified_identity
from app.modules.identity.models import Role, User, UserRole
from app.modules.identity.request_limits import require_authenticated_rate_limit
from app.workers import health, reminders

URL = os.getenv("ML216_TEST_DATABASE_URL")
pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(not URL, reason="Requires ML216_TEST_DATABASE_URL"),
]


async def test_persistence_concurrency_and_recovery():
    engine = create_async_engine(URL)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with sessions() as db:
            assert all(item["status"] == "unknown" for item in (await health.status(db)).values())

        async def write(kind, succeeded):
            async with sessions.begin() as db:
                await health.record(db, kind, succeeded)

        await asyncio.gather(*(write(kind, True) for kind in health.LIMITS for _ in range(5)))
        async with sessions() as db:
            assert {v["status"] for v in (await health.status(db)).values()} == {"healthy"}
            rows = (
                await db.scalars(select(JobRun).where(JobRun.job_type == "reminder_health"))
            ).all()
            assert len(rows) == 2
        # A later completion must survive an earlier transaction holding the row lock.
        async with sessions() as first:
            await health.record(first, "doses", False)
            later = asyncio.create_task(write("doses", True))
            await asyncio.sleep(0.1)
            assert not later.done()
            await first.commit()
            await asyncio.wait_for(later, timeout=5)
        async with sessions() as db:
            assert (await health.status(db))["doses"]["status"] == "healthy"
        # An older statement blocked on a row lock must not overwrite a newer outcome.
        async with sessions() as first:
            await first.scalar(
                select(JobRun).where(JobRun.job_key == health.PREFIX + "doses").with_for_update()
            )
            older = asyncio.create_task(write("doses", False))
            await asyncio.sleep(0.1)
            assert not older.done()
            await health.record(first, "doses", True)
            await first.commit()
            await asyncio.wait_for(older, timeout=5)
        async with sessions() as db:
            assert (await health.status(db))["doses"]["status"] == "healthy"
        for kind in health.LIMITS:
            await write(kind, False)
        async with sessions() as db:
            assert {v["status"] for v in (await health.status(db)).values()} == {"failed"}
        for kind in health.LIMITS:
            await write(kind, True)
        async with sessions.begin() as db:
            assert {v["status"] for v in (await health.status(db)).values()} == {"healthy"}
            await db.execute(
                update(JobRun)
                .where(JobRun.job_type == "reminder_health")
                .values(finished_at=JobRun.finished_at - timedelta(minutes=6))
            )
        async with sessions() as db:
            assert {v["status"] for v in (await health.status(db)).values()} == {"stale"}
        for kind in health.LIMITS:
            await write(kind, True)
        async with sessions() as db:
            assert {v["status"] for v in (await health.status(db)).values()} == {"healthy"}
    finally:
        await engine.dispose()


async def test_http_admin_access():
    engine = create_async_engine(URL)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    identities = {}
    async with sessions.begin() as db:
        for name in ("admin", "super_admin", "patient"):
            role = await db.scalar(select(Role).where(Role.code == name))
            if role is None:
                role = Role(code=name, label=name)
                db.add(role)
                await db.flush()
            user = User(
                firebase_uid=f"synthetic-{uuid4()}", display_name="Synthetic", status="active"
            )
            db.add(user)
            await db.flush()
            db.add(UserRole(user_id=user.id, role_id=role.id))
            identities[name] = user.firebase_uid

    async def database():
        async with sessions() as db:
            yield db

    async def allow_rate_limit():
        pass

    selected = {"uid": identities["admin"]}

    async def identity():
        return selected

    previous = getattr(app.state, "audit_session_factory", None)
    app.state.audit_session_factory = sessions
    try:
        with patch.dict(
            app.dependency_overrides,
            {
                get_session: database,
                get_verified_identity: identity,
                require_authenticated_rate_limit: allow_rate_limit,
            },
        ):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                for name, expected in (("admin", 200), ("super_admin", 200), ("patient", 403)):
                    selected["uid"] = identities[name]
                    response = await client.get("/api/v1/admin/operations/reminder-health")
                    assert response.status_code == expected, response.text
                del app.dependency_overrides[get_verified_identity]
                response = await client.get("/api/v1/admin/operations/reminder-health")
                assert response.status_code == 401, response.text
    finally:
        if previous is None:
            del app.state.audit_session_factory
        else:
            app.state.audit_session_factory = previous
        await engine.dispose()


async def test_worker_pass_failure_and_recovery_persist_for_both_tasks():
    engine = create_async_engine(URL)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        with (
            patch.object(reminders, "async_session", sessions),
            patch.object(reminders, "close_db", AsyncMock()),
        ):
            for kind in health.LIMITS:
                with pytest.raises(RuntimeError):
                    await reminders._run_pass(
                        AsyncMock(side_effect=RuntimeError("synthetic")), kind
                    )
            async with sessions() as db:
                assert {v["status"] for v in (await health.status(db)).values()} == {"failed"}
            for kind in health.LIMITS:
                await reminders._run_pass(AsyncMock(), kind)
            async with sessions() as db:
                assert {v["status"] for v in (await health.status(db)).values()} == {"healthy"}
    finally:
        await engine.dispose()


async def test_http_database_unavailable_returns_error():
    request_engine = create_async_engine(URL)
    request_sessions = async_sessionmaker(request_engine, expire_on_commit=False)
    bad_url = make_url(URL).set(host="127.0.0.1", port=1, query={})
    audit_engine = create_async_engine(bad_url, connect_args={"timeout": 1})
    audit_sessions = async_sessionmaker(audit_engine)
    firebase_uid = f"synthetic-audit-unavailable-{uuid4()}"

    async with request_sessions.begin() as db:
        role = await db.scalar(select(Role).where(Role.code == "admin"))
        if role is None:
            role = Role(code="admin", label="Admin")
            db.add(role)
            await db.flush()
        user = User(firebase_uid=firebase_uid, display_name="Synthetic", status="active")
        db.add(user)
        await db.flush()
        db.add(UserRole(user_id=user.id, role_id=role.id))

    async def database():
        async with request_sessions() as db:
            yield db

    async def identity():
        return {"uid": firebase_uid}

    async def allow_rate_limit():
        pass

    previous = getattr(app.state, "audit_session_factory", None)
    app.state.audit_session_factory = audit_sessions
    try:
        with patch.dict(
            app.dependency_overrides,
            {
                get_session: database,
                get_verified_identity: identity,
                require_authenticated_rate_limit: allow_rate_limit,
            },
        ):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                response = await client.get("/api/v1/admin/operations/reminder-health")
                assert response.status_code == 503
                assert response.json()["code"] == "AUDIT_UNAVAILABLE"
    finally:
        if previous is None:
            del app.state.audit_session_factory
        else:
            app.state.audit_session_factory = previous
        await audit_engine.dispose()
        await request_engine.dispose()
