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
