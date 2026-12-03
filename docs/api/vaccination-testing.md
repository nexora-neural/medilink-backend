# ML-126 vaccination API verification

## Date filter semantics

`GET /api/v1/patients/{patient_id}/vaccinations` accepts `from` and `to` together as timezone-aware RFC3339 timestamps. They filter the creation time of the current active version: `created_at >= from AND created_at < to`.

`from` is inclusive; `to` is exclusive. These filters do not select the vaccination administration date (`administered_on`). For example, a vaccination administered in January but recorded in June is included in its June creation window. A correction is a newly created version and uses that replacement's creation time. Superseded versions remain available through the history endpoint. List ordering remains `administered_on DESC, id DESC`.

Equivalent timezone offsets select the same window. Both bounds must be supplied, with `from < to`; missing bounds, reversed/equal windows and timezone-less timestamps return `422 VALIDATION_ERROR`.

## Run the complete PostgreSQL suite

From the backend repository root, with its virtual environment active and PostgreSQL running:

```powershell
python scripts/verify_ml126_postgres.py
```

Install the project's normal Python dependencies first. The runner loads the usual database configuration (`DB_HOST`, `DB_PORT`, `DB_USER`, `DB_PASSWORD`, normally from `.env`). The PostgreSQL role must be able to connect to `postgres`, create databases and remove the temporary database it owns.

The runner creates a uniquely named `ml126_verify_*` database, runs `alembic upgrade head`, executes the vaccination service, contract, history and security tests, then drops only that database in a `finally` block. It returns a nonzero exit code when migration or tests fail. It overrides the database name for its child processes, leaving the normal application database unchanged.

It supplies these variables to the test process:

| Variable | Purpose |
| --- | --- |
| `DB_NAME` | Newly created temporary database |
| `ML126_TEST_DATABASE_URL` | SQLAlchemy asyncpg URL for that database |
| `ML126_DISPOSABLE_DATABASE=1` | Enables the concurrent test that commits synthetic fixtures for separate connections |

Without `ML126_TEST_DATABASE_URL`, PostgreSQL tests skip. Without `ML126_DISPOSABLE_DATABASE=1`, the concurrency test skips. Use the runner to verify the full suite; set the disposable flag only for a database that can be discarded after the run.

## Coverage

- Doctor and patient listing, non-empty projection and pagination.
- Creation-time boundaries, timezone offsets and invalid filter windows.
- Complete retained version history and newest-first history pagination.
- Expired/revoked grant and ended consultation denial for create/correction.
- Retry replay, changed-payload idempotency conflict and retained audit records.
- Atomic rollback when audit persistence fails.
- Two overlapping correction transactions with separate database sessions: one `201`, one `409 STALE_VERSION`.

The security test class inherits history tests, so pytest also runs those cases through the subclass. The existing concurrent fixture may emit `SAWarning: transaction already deassociated from connection` when cleanup rolls back an already committed outer transaction; that warning does not replace the concurrent-result assertions.
