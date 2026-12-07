"""Validate seed targets and migration state before local data changes."""

from collections.abc import Mapping
from pathlib import Path

from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
ENVIRONMENTS = frozenset({"local", "development", "dev", "test"})


def validate_target(environ: Mapping[str, str]) -> None:
    """Require explicit local settings so defaults cannot select a database."""
    if environ.get("APP_ENV", "").lower() not in ENVIRONMENTS:
        raise ValueError("APP_ENV must explicitly select a development or test environment")
    if environ.get("DB_HOST", "").lower() not in LOCAL_HOSTS:
        raise ValueError("DB_HOST must explicitly select a local database")
    for key in ("DB_PORT", "DB_NAME", "DB_USER", "PRIVATE_UPLOAD_DIR"):
        if not environ.get(key, "").strip():
            raise ValueError(f"{key} must be explicitly configured")
    database_name = environ["DB_NAME"].strip().lower()
    if not any(
        marker in database_name
        for marker in ("seed", "test", "demo", "qa", "local", "dev", "sandbox")
    ):
        raise ValueError(
            "DB_NAME must identify a dedicated local development, seed, demo, or test database"
        )
    try:
        port = int(environ["DB_PORT"])
    except ValueError as exc:
        raise ValueError("DB_PORT must be a valid port") from exc
    if not 1 <= port <= 65535:
        raise ValueError("DB_PORT must be a valid port")
    root = Path(environ["PRIVATE_UPLOAD_DIR"]).expanduser()
    if root.is_symlink() or not root.is_absolute():
        raise ValueError("PRIVATE_UPLOAD_DIR must be an absolute non-symlink path")


async def require_migrations(connection: AsyncConnection, config_path: Path) -> None:
    """Require the live database revision set to match all Alembic heads."""
    config = Config(str(config_path))
    script = ScriptDirectory.from_config(config)
    expected = set(script.get_heads())
    actual = set(
        await connection.run_sync(lambda c: MigrationContext.configure(c).get_current_heads())
    )
    if not expected or actual != expected:
        raise RuntimeError("Database migration revision does not match Alembic heads")
    await connection.execute(text("SELECT 1"))
