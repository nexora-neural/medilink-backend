"""Transaction behavior for the reusable identity seed entry point."""

import os

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.database.seed_demo import seed_connection


@pytest.mark.asyncio
async def test_seed_connection_obeys_caller_transaction():
    url = os.environ.get("DEMO_SEED_TEST_DATABASE_URL")
    if not url:
        pytest.skip("Requires a disposable migrated PostgreSQL database")
    engine = create_async_engine(url)
    try:
        async with engine.connect() as connection:
            before = await connection.scalar(text("SELECT count(*) FROM users"))
            roles_before = await connection.scalar(text("SELECT count(*) FROM roles"))
            await connection.rollback()
            transaction = await connection.begin()
            await seed_connection(connection)
            during = await connection.scalar(text("SELECT count(*) FROM users"))
            assert during >= before
            await transaction.rollback()
            assert await connection.scalar(text("SELECT count(*) FROM users")) == before
            assert await connection.scalar(text("SELECT count(*) FROM roles")) == roles_before
            await connection.rollback()

            async with connection.begin():
                await seed_connection(connection)
            assert await connection.scalar(text("SELECT count(*) FROM users")) >= max(before, 6)
            assert await connection.scalar(text("SELECT count(*) FROM roles")) >= max(
                roles_before, 6
            )
    finally:
        await engine.dispose()
