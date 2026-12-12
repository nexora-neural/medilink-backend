# MediLink local development and QA seed setup

This guide describes the local synthetic-data seeder in app.database.seed. It creates deterministic database records and private document fixtures for development and QA. The seed CLI makes local database/storage changes only. The separate opt-in operator provisioning command can create Firebase test identities; see [shared test accounts](shared-test-accounts.md).

## Profiles and measured first-run volume

| Profile | Patients | Doctors | Pharmacists | Lab staff | Admins | Super admins | Organizations | Applications | Files |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| demo | 5 | 3 | 2 | 2 | 2 | 1 | 5 | 10 | 35 |
| qa | 100 | 20 | 10 | 10 | 5 | 2 | 30 | 100 | 500 |

On fresh local PostgreSQL 17.12 databases on 2026-12-08, seed version 2 created 772 owned rows and 35 files for demo, and 16,584 owned rows and 500 files for QA. Shared baseline roles and legacy identity examples were already present, so each run also reported 48 and 1,188 existing rows respectively. Counts vary when compatible seed records already exist; each apply summary reports actual counts.

QA data supplies large lists, varied dates/statuses, organization and authorization boundaries, and historical examples. All generated names, clinical values, and documents are fictional.

## Requirements

- CPython 3.13.13, selected by the repository’s .python-version.
- PostgreSQL with every checked-in Alembic head applied. PostgreSQL 17 was used for recorded verification.
- A dedicated local database. The CLI requires APP_ENV to be local, development, dev, or test; DB_HOST to be localhost, 127.0.0.1, or ::1; and a clearly named local/test/seed/demo/QA database.
- A dedicated private file directory outside public/static files. Its path must be absolute and not a symlink.
- Packages from requirements-dev.lock.

## Install dependencies

### macOS

These commands were exercised on macOS with CPython 3.13.13.

~~~sh
python3.13 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-dev.lock
~~~

### Linux

These commands are guidance and have not been separately run. Install your distribution's Python 3.13 and venv/pip packages first; package-manager names vary by distribution.

~~~sh
python3.13 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements-dev.lock
~~~

### Windows PowerShell

These commands are guidance and have not been tested on Windows.

~~~powershell
py -3.13 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements-dev.lock
~~~

Create an empty database with your local PostgreSQL administration tool or psql. Syntax may differ by platform and installation.

## Configure a local environment

Copy .env.example to .env, then set local values. Do not commit .env, database passwords, Firebase credentials, or real patient information. Replace the relative private-upload example with an absolute path.

~~~dotenv
APP_ENV=local
DB_HOST=127.0.0.1
DB_PORT=5432
DB_NAME=medilink_seed_dev
DB_USER=your_local_postgres_user
DB_PASSWORD=your_local_postgres_password
PRIVATE_UPLOAD_DIR=/absolute/path/to/medilink-private-seed-files
~~~

The backend builds its connection from DB_HOST, DB_PORT, DB_NAME, DB_USER, and DB_PASSWORD. DB_URL is not required. The CLI loads the repository-root .env before validating the target. It then requires the live database migration heads to match the checked-in Alembic heads.

After creating the dedicated database, apply migrations:

~~~sh
python -m alembic upgrade head
~~~

Never point the seeder at production, staging, a shared team database, or a database containing real clinical data.

## Run the seed CLI

These list options do not connect to PostgreSQL:

~~~sh
python -m app.database.seed --list-profiles
python -m app.database.seed --list-scenarios
~~~

Review a dry run before applying. It rolls back database changes and creates planned assets only in a temporary directory; it does not create or change the configured private storage directory.

~~~sh
python -m app.database.seed --profile demo --dry-run --json
python -m app.database.seed --profile qa --dry-run --json
~~~

The deterministic profiles use fixed, transactionally connected entity sets. Module-only subsets and custom scale overrides are intentionally not exposed because they could create incomplete clinical relationships. Use a fresh dedicated database and private storage directory after changing the seed version or profile composition.

Apply a profile:

~~~sh
python -m app.database.seed --profile demo --apply
python -m app.database.seed --profile qa --apply
~~~

Applying is repeatable. Deterministic identifiers and a PostgreSQL advisory transaction lock prevent duplicate rows when runs are retried or overlap. Existing compatible rows and files are retained. The private-storage ownership manifest is written with restricted permissions.

Choose a reproducible reference date when creating time-relative fixtures. The date defaults to today. Use --json for machine-readable summaries and --verbose for diagnostic output.

~~~sh
python -m app.database.seed --profile qa --apply --reference-date 2026-12-07 --json
python -m app.database.seed --profile qa --apply --verbose
~~~

Verify the applied profile:

~~~sh
python -m app.database.seed --profile demo --verify --json
python -m app.database.seed --profile qa --verify --json
~~~

Verification checks expected profile data, manifest-owned row snapshots, and private-file hashes. It does not contact Firebase or prove that every record is exposed through a UI or authenticated API.

## Reset behavior

Preview the records and files owned by the selected profile:

~~~sh
python -m app.database.seed --profile qa --reset --json
~~~

Reset checks that manifest-owned rows/files have not changed. It refuses before deleting anything when the profile owns append-only history. The measured QA profile had 79 verification decisions and 200 report identities that are protected from deletion. Do not disable triggers or manually delete history.

Only run the confirmed command when the preview says fully_resettable is true and the displayed rows/files are the intended seed-owned data:

~~~sh
python -m app.database.seed --profile demo --reset --confirm-reset
~~~

Fresh seed journeys include an active clinic and an approved doctor membership for every clinical grant. For seed data created before ML-296, legacy organization-less grants are denied. Use a fresh dedicated local database and seed again for the updated synthetic journeys. Existing clinical grants must be recreated through patient consent.

To get a completely clean profile, create a new dedicated local database and a new private directory, apply migrations, and seed that profile there. A confirmed reset can execute only when no append-only rows prevent it; it does not promise that every profile can be fully deleted.

## Optional Firebase test-project setup

For the default 22-account setup and two-command developer workflow, use [shared-test-accounts.md](shared-test-accounts.md). The older patient/doctor map below remains supported separately.

The seed CLI itself needs no Firebase settings and makes no Firebase requests. For a separate interactive authentication test, use a dedicated Firebase test project and its existing test accounts. Configure the backend's Firebase project ID and local Application Default Credentials only when the API needs to verify a test token. The legacy test-account sign-in helper may also need the test project's Web API key. Keep service-account files and API configuration out of source control, restrict them to the test project, and never point a test flow at production. No Firebase configuration, user creation, or login was performed for this seed goal.

The seeder does not create or modify Firebase users. It creates synthetic database identities such as seed:qa:patient:001 and placeholder addresses under example.invalid. They are not login credentials.

For interactive API tests, prepare accounts in a dedicated Firebase test project separately and ensure their UIDs already exist locally with the required role/profile. An optional JSON map can associate the first seeded patient and doctor journeys with those existing UIDs:

~~~json
{
  "qa-patient": {
    "role": "patient",
    "firebase_uid": "REPLACE_WITH_EXISTING_TEST_PROJECT_UID"
  },
  "qa-doctor": {
    "role": "doctor",
    "firebase_uid": "REPLACE_WITH_EXISTING_TEST_PROJECT_UID"
  }
}
~~~

Save the map outside the repository with owner-only permissions. Use it for a preview and then an apply:

~~~sh
python -m app.database.seed --profile qa --dry-run --account-map /secure/local/path/accounts.json --patient-account qa-patient --doctor-account qa-doctor
python -m app.database.seed --profile qa --apply --account-map /secure/local/path/accounts.json --patient-account qa-patient --doctor-account qa-doctor
~~~

The map associates journeys only. It does not create accounts, grant or approve roles, issue tokens, change MFA, or contact Firebase. The patient and doctor must be different identities. Never put passwords or service-account keys in this file. Live Firebase sign-in and MFA were not tested.

## Private generated files

The seed writes deterministic synthetic PNG, JPEG, and PDF files for reports, prescription/OCR examples, and professional verification evidence into PRIVATE_UPLOAD_DIR. Files are exclusively created with restricted permissions. The manifest records file hashes and row ownership. Do not move, edit, rename, or replace seed-owned files before verifying or previewing reset.

Invalid MIME, truncated image/PDF, and unsupported-binary examples are generated in memory for unit tests; the profile does not store these malformed files.

## Tests and verification

Activate the virtual environment and run:

~~~sh
pytest -q
ruff check app/database/seed_demo.py app/database/seed_synthetic_journeys.py app/database/seed.py app/database/seeding tests/test_seed_accounts.py tests/test_seed_assets.py tests/test_seed_cli.py tests/test_seed_demo_transaction.py tests/test_seed_lab_reports_postgres.py tests/test_seed_migrations.py tests/test_seed_ownership.py tests/test_seed_preflight.py tests/test_synthetic_journeys_postgres.py
~~~

PostgreSQL integration tests require DEMO_SEED_TEST_DATABASE_URL to point to a dedicated migrated local database containing the legacy role/identity foundation. Do not use a database with real data. The test suite runs transactional checks and directs file fixtures to temporary private storage where needed.

## Troubleshooting

| Message or symptom | Likely cause and fix |
| --- | --- |
| APP_ENV must explicitly select a development or test environment | Set APP_ENV=local or APP_ENV=test in the repository .env. |
| DB_HOST must explicitly select a local database | Use localhost, 127.0.0.1, or ::1; remote hosts are rejected. |
| DB_NAME must identify a dedicated database | Use a clear local name such as medilink_seed_dev. |
| Migration revision mismatch | Run python -m alembic upgrade head against the same configured database and check which .env was loaded. |
| Private path is not absolute or is a symlink | Use a dedicated absolute directory outside public/static assets. |
| Identity or storage collision | Preserve the existing item; use a fresh dedicated database and private directory. |
| Reset reports append-only rows | This is a safety block. Use a fresh database; do not bypass audit-retention triggers. |
| Reapply creates zero rows | This is expected for a previously applied deterministic profile; run --verify. |
| A synthetic UID cannot sign in | Synthetic UIDs are database fixtures. Prepare a separate Firebase test account and map its pre-existing UID if needed. |

## Architecture

- app/database/seed.py: CLI, preflight, transaction orchestration, dry-run, verification, and guarded reset.
- app/database/seeding/profiles.py: profile sizes and scenario catalogue.
- identifiers.py: stable namespaced identifiers.
- identities.py: synthetic accounts, professional profiles, organizations, memberships, and verification examples.
- workflows.py: connected patient, clinical, medication, pharmacy, laboratory, report, and notification fixtures.
- assets.py: deterministic document generation and malformed in-memory fixtures.
- ownership.py: restricted manifest, database row snapshots, file hashes, and guarded reset support.
- preflight.py: local-only target and Alembic-head checks.
- validation.py: profile integrity checks.
- seed_demo.py and seed_synthetic_journeys.py: shared foundation and journey builders reused by the unified CLI.

## Known boundaries and future MFA compatibility

The records are fictional and are not clinical advice. PostgreSQL tests verify persistence, linkage, selected API behavior, and authorization guards with synthetic identities. They do not prove a full browser workflow, live Firebase token verification, MFA, or frontend pages. The separately audited frontend is a starter shell; use available backend APIs and tests until a complete client exists.

Authentication remains separate from profile data. For future MFA-enabled QA, use dedicated Firebase test accounts and obtain tokens through the approved test login flow. The seeder must continue to avoid passwords/service-account credentials and must not treat a database role as proof of authentication.
