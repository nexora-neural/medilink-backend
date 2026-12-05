"""Run reminder checks on two freshly migrated, disposable PostgreSQL databases."""

import asyncio
import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.verify_ml172_postgres import database_action  # noqa: E402


def main():
    from app.database.session import DB_URL

    names = ["ml216_test_" + uuid4().hex for _ in range(2)]
    created = []
    result = 1
    try:
        for name in names:
            asyncio.run(database_action(DB_URL, name, create=True))
            created.append(name)
            env = os.environ.copy()
            env.update(
                DB_HOST=DB_URL.host or "localhost",
                DB_PORT=str(DB_URL.port or 5432),
                DB_USER=DB_URL.username or "postgres",
                DB_PASSWORD=DB_URL.password or "",
                DB_NAME=name,
            )
            subprocess.run(
                [sys.executable, "-m", "alembic", "upgrade", "head"], cwd=ROOT, env=env, check=True
            )
        url = DB_URL.set(database=names[0]).render_as_string(hide_password=False)
        env.update(
            ML198_TEST_DATABASE_URL=url,
            ML170_TEST_DATABASE_URL=url,
            ML216_TEST_DATABASE_URL=url,
            ML170_CONCURRENCY_DATABASE_URL=DB_URL.set(database=names[1]).render_as_string(
                hide_password=False
            ),
        )
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "-q",
                "tests/test_reminder_health.py",
                "tests/test_ml216_verification_script.py",
                "tests/test_reminder_health_postgres.py",
                "tests/test_ml198_vaccination_due_postgres.py",
                "tests/test_ml170_dose_occurrences_postgres.py",
            ],
            cwd=ROOT,
            env=env,
        ).returncode
    except Exception as error:
        print(f"Verification setup failed: {type(error).__name__}", flush=True)
    finally:
        for name in created:
            try:
                asyncio.run(database_action(DB_URL, name, create=False))
                print(f"Removed disposable database {name}", flush=True)
            except Exception as error:
                print(f"Could not remove disposable database {name}: {type(error).__name__}")
                result = 1
    return result


if __name__ == "__main__":
    raise SystemExit(main())
