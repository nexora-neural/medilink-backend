# Reminder workers (ML-198)

Install the backend's locked dependencies and migrate the local PostgreSQL
database with `python -m alembic upgrade head`. Run a Redis broker reachable by
Beat and the worker. Redis transports reminder jobs. PostgreSQL stores
schedules, preferences and notifications.

The worker reads the same `DB_*` configuration as the API and defaults to
`REMINDER_BROKER_URL=redis://127.0.0.1:6379/0`. Set the broker URL in both
processes if the broker runs elsewhere.

Run the following from the backend directory with the virtual environment
active. On Windows, run the broker and Celery commands in a Linux environment
such as WSL, with PostgreSQL reachable from that environment.

```sh
mkdir -p data
python -m celery -A app.workers.reminders:app worker --pool=solo --loglevel=INFO
```

In a second terminal, start one scheduler for the deployment:

```sh
python -m celery -A app.workers.reminders:app beat --loglevel=INFO --schedule=data/reminder-beat
```

Stop the standalone `python -m app.workers.dose_occurrences` poller before
starting Beat. Beat schedules dose generation and delivery every two seconds
and checks today's recorded vaccination due dates every minute. A vaccination
pass commits up to 100 candidates per batch and finishes the selected due date
even if midnight falls between batches or before a retry. Keep exactly
one Beat process when running additional reminder workers.

`GET /api/v1/admin/operations/reminder-health` reports each of `doses` and
`vaccinations` as `unknown` (no completed evidence yet), `healthy`, `failed`,
or `stale`, with its last completion time. Successful evidence expires after
120 seconds for doses and 300 seconds for vaccinations. A subsequent successful
pass restores healthy status. These thresholds include scheduling and retry
slack; tune them with operational experience. The signal reflects completed
passes, including idle passes, so it detects an absent Beat, broker or worker;
it does not diagnose which component failed or guarantee notification delivery.
Evidence is stored in PostgreSQL; if it is unavailable, the API cannot determine
status and returns an error (the request-audit middleware may return 503).
Startup before the first pass is unknown, never healthy. Existing active admin
and super-admin account-support authorization applies; ordinary users cannot
read it. Monitoring should treat unknown and an unavailable status response as
requiring attention. If recording a failure also fails, the previous success
can remain healthy until its freshness limit expires. The latest recorded outcome
supersedes the prior one, including when multiple workers overlap. These two
bounded records use `job_runs`, so a failed reminder pass contributes to the
existing failed-job count and appears in the operations job list.

The frontend health view is proposed in [frontend PR #108](https://github.com/nexora-neural/medilink-frontend/pull/108).
It links from the admin and super-admin dashboards, displays the two jobs
separately, refreshes every 30 seconds, and shows unavailable and recovery
states. It also handles access denial and expired sessions. The PR remains open;
its review reports a direct-page reload issue requiring investigation.

After a restart, occurrences still catch up in batches. Dose and snooze
notifications older than 15 minutes and vaccinations due on past calendar days
are skipped. Duplicate tasks and retries use database row locks and the unique
notification key. An accepted report is published with its notification in the
same PostgreSQL transaction.

To run the focused PostgreSQL checks, point `ML198_TEST_DATABASE_URL` and
`ML170_TEST_DATABASE_URL` at a disposable migrated database, and
`ML170_CONCURRENCY_DATABASE_URL` at a separate disposable migrated database.
Use synthetic test data.

```sh
python -m pytest -q tests/test_ml198_vaccination_due_postgres.py tests/test_ml170_dose_occurrences_postgres.py
```

`python scripts/verify_ml216_postgres.py` creates two randomly named disposable
databases using the local PostgreSQL configuration, migrates them, runs the
reminder and health tests, and drops them. It requires database creation rights.
On Windows with Ubuntu WSL and Redis installed, `python
scripts/demo_ml216_worker_health.py` runs an isolated synthetic stop/restart
demonstration. It takes over five minutes, creates a temporary database and
Redis instance, and uses a test-only identity override in its local API process.
Neither script requires access to real patient records.
