"""Migration preflight checks on an explicitly supplied disposable database."""

import os
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.database.seeding.preflight import require_migrations


@pytest.mark.asyncio
async def test_migration_preflight_accepts_head_and_rejects_stale_revision():
    url = os.environ.get("DEMO_SEED_TEST_DATABASE_URL")
    if not url:
        pytest.skip("Requires a disposable migrated PostgreSQL database")
    engine = create_async_engine(url)
    try:
        async with engine.connect() as connection:
            transaction = await connection.begin()
            try:
                await require_migrations(connection, Path("alembic.ini"))
                await connection.execute(text("UPDATE alembic_version SET version_num = 'stale'"))
                with pytest.raises(RuntimeError, match="migration revision"):
                    await require_migrations(connection, Path("alembic.ini"))
            finally:
                await transaction.rollback()
    finally:
        await engine.dispose()
