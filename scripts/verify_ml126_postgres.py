"""Run ML-126 tests against a newly migrated, disposable PostgreSQL database."""

import asyncio
import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import asyncpg


async def main():
    project = Path(__file__).resolve().parents[1]
    if not (project / "tests/test_vaccination_security_postgres.py").is_file():
        raise SystemExit("Expected ML-126 PostgreSQL tests under the repository tests directory.")
    sys.path.insert(0, str(project))
    from app.database.session import DB_URL

    name = "ml126_verify_" + uuid4().hex[:12]
    connection = await asyncpg.connect(
        host=DB_URL.host,
        port=DB_URL.port,
        user=DB_URL.username,
        password=DB_URL.password,
        database="postgres",
        timeout=10,
    )
    created = False
    try:
        await connection.execute('CREATE DATABASE "' + name + '"')
        created = True
        print("Created disposable ML-126 verification database.", flush=True)
        env = os.environ.copy()
        env["DB_NAME"] = name
        env["ML126_DISPOSABLE_DATABASE"] = "1"
        env["ML126_TEST_DATABASE_URL"] = DB_URL.set(database=name).render_as_string(
            hide_password=False
        )
        subprocess.run(
            [sys.executable, "-m", "alembic", "upgrade", "head"],
            env=env,
            cwd=project,
            check=True,
        )
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "tests/test_vaccination_service.py",
                "tests/test_vaccination_history_contract.py",
                "tests/test_vaccination_history_postgres.py",
                "tests/test_vaccination_security_postgres.py",
                "-v",
                "--tb=short",
            ],
            env=env,
            cwd=project,
            check=False,
        )
        return result.returncode
    finally:
        if created:
            await connection.execute('DROP DATABASE "' + name + '" WITH (FORCE)')
            print("Removed disposable ML-126 verification database.", flush=True)
        await connection.close()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
