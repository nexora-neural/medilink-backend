# Synthetic clinical demo data

The unified local seed CLI supersedes the earlier two-command workflow. Use the developer and QA instructions in [seed-setup.md](seed-setup.md), the scenario matrix in [seed-qa-guide.md](seed-qa-guide.md), and the evidence matrix in [seed-coverage.md](seed-coverage.md).

Quick start from the repository root with an isolated local PostgreSQL database and private upload directory configured in .env:

~~~sh
python -m alembic upgrade head
python -m app.database.seed --profile demo --dry-run --json
python -m app.database.seed --profile demo --apply
python -m app.database.seed --profile demo --verify --json
~~~

The older seed_demo and seed_synthetic_journeys commands remain for existing focused integration tests and backward compatibility. Use app.database.seed for new demo/QA data because it validates local targets, checks Alembic heads, tracks owned data, generates private assets, verifies profile integrity, and coordinates repeat runs.

Records and documents are fictional. The CLI creates no Firebase users and stores no passwords or credentials. An optional patient/doctor map associates journeys with pre-existing local identities; it does not create users, grant roles, approve professionals, or contact Firebase.

Reset preview is read-only. Confirmed reset refuses before deleting when a profile owns append-only verification-decision history. Use a fresh local database and private directory for a fully clean profile; do not bypass retention triggers.

Database tests use synthetic identities and replace or mock authentication. They do not certify live Firebase login, MFA, a complete browser workflow, OCR execution, reminder delivery, or the placeholder pharmacy dispensing API.
