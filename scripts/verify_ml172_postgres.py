"""Create a disposable database, migrate it, run ML-172 checks, and remove it.

Run from the repository root: python scripts/verify_ml172_postgres.py
Uses the local .env PostgreSQL credentials; requires CREATEDB permission.
"""

import asyncio
import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


async def database_action(url, name, *, create):
    engine = create_async_engine(
        url.set(database="postgres"),
        isolation_level="AUTOCOMMIT",
        connect_args={"timeout": 5},
        hide_parameters=True,
    )
    try:
        async with engine.connect() as connection:
            # Identifier consists only of a fixed prefix and generated hex digits.
            if create:
                await connection.execute(text(f'CREATE DATABASE "{name}"'))
            else:
                await connection.execute(text(f'DROP DATABASE "{name}" WITH (FORCE)'))
    finally:
        await engine.dispose()


def main():
    from app.database.session import DB_URL

    name = "ml172_test_" + uuid4().hex
    created = False
    try:
        asyncio.run(database_action(DB_URL, name, create=True))
        created = True
        environment = os.environ.copy()
        environment.update(
            {
                "DB_HOST": DB_URL.host or "localhost",
                "DB_PORT": str(DB_URL.port or 5432),
                "DB_USER": DB_URL.username or "postgres",
                "DB_PASSWORD": DB_URL.password or "",
                "DB_NAME": name,
                "ML154_TEST_DATABASE_URL": DB_URL.set(database=name).render_as_string(
                    hide_password=False
                ),
            }
        )
        subprocess.run(
            [sys.executable, "-m", "alembic", "upgrade", "head"],
            cwd=ROOT,
            env=environment,
            check=True,
        )
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "tests/test_ml172_templates.py",
                "tests/test_ml154_lifecycle_contract.py",
                "tests/test_ml154_lifecycle_postgres.py",
                "tests/test_prescription_ocr_template_models.py",
                "-q",
            ],
            cwd=ROOT,
            env=environment,
        )
        return result.returncode
    except subprocess.CalledProcessError:
        print("Migration failed; see migration output above.")
        return 1
    except Exception as error:
        print(f"PostgreSQL verification could not run ({type(error).__name__}).")
        print("Check the local PostgreSQL service and .env credentials/CREATEDB permission.")
        return 1
    finally:
        if created:
            try:
                asyncio.run(database_action(DB_URL, name, create=False))
                print("Removed the disposable verification database.")
            except Exception:
                print(f"Could not remove the disposable database: {name}")


if __name__ == "__main__":
    raise SystemExit(main())
