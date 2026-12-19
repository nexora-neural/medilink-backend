# MediLink Backend

FastAPI backend for the **MediLink** connected healthcare platform, structured as a modular monolith (**router → service → repository → database**) with PostgreSQL, Redis, Alembic migrations, and Firebase Authentication.

---

## Project Repositories
- **Main Documentation Repository:** https://github.com/nexora-neural/medilink-docs (contains `/Documents`: Proposal, WBS, SRS, ER Diagram, API Documentation)
- **Frontend Repository:** https://github.com/nexora-neural/medilink-frontend
- **Backend Repository:** https://github.com/nexora-neural/medilink-backend

---

## Technology & Runtime Requirements
- **Runtime:** Python `3.13` (`.python-version`)
- **Framework:** FastAPI, Pydantic v2, Uvicorn
- **Database & Migrations:** PostgreSQL (17/18), SQLAlchemy (async), `asyncpg`, Alembic
- **Broker / Cache:** Redis (reminders & background jobs)
- **Authentication:** Firebase Admin SDK + Role-Based Access Control (RBAC)

---

## Project Architecture & Folder Structure
```text
medilink-backend/
├── app/
│   ├── main.py                         # FastAPI application entrypoint, CORS & router registration
│   ├── core/                           # Settings, async DB engine, Firebase auth, rate limits, logging
│   ├── database/
│   │   ├── models.py                   # Central SQLAlchemy ORM model registry
│   │   ├── seed.py                     # CLI seeder for local demo & QA profiles
│   │   └── seeding/                    # Synthetic fixture generators & verification checks
│   └── modules/                        # Modular monolith domain packages (router → service → repository)
│       ├── accounts/                   # User profiles, auth onboarding, role/org context
│       ├── administration/             # Admin & Super Admin orgs, applications, account support, operations
│       ├── clinical_records/           # Conditions, allergies, diagnoses, notes & corrections
│       ├── prescriptions/              # Doctor prescriptions, templates, PDF export & pharmacy sharing
│       ├── medication/                 # Medication schedules, dose occurrences, adherence & snooze
│       ├── dispensing/                 # Pharmacist dispensing events & history
│       ├── reports/                    # Lab & patient reports, lab upload requests & corrections
│       ├── documents/                  # Private file upload/download & storage management
│       ├── measurements/               # Patient health measurements & trends
│       ├── vaccinations/               # Vaccination records & versioning
│       ├── notifications/              # In-app notifications & preferences
│       ├── audit/                      # Access history & privileged audit logging
│       └── fhir/                       # Limited FHIR R4 Patient & MedicationRequest export endpoints
├── alembic/                            # Database schema migration scripts
├── tests/                              # Pytest unit & integration test suites
├── docs/                               # Setup, seeding & QA guides
├── requirements.lock                   # Pinned Python dependencies
└── pyproject.toml                      # Project & tool configuration
```

---

## Configuration & Setup

1. **Create a virtual environment and install dependencies:**
   ```bash
   python3 -m venv .venv
   source .venv/bin/activate
   pip install -r requirements.lock
   ```
2. **Configure environment variables:**
   Create `.env` with your PostgreSQL connection (`DB_HOST`, `DB_PORT`, `DB_NAME`, `DB_USER`, `DB_PASSWORD`), `REDIS_URL` / `REMINDER_BROKER_URL`, `CORS_ORIGINS` (e.g., `["http://localhost:4200"]`), `PRIVATE_UPLOAD_DIR`, and Firebase credentials.
3. **Run database migrations:**
   ```bash
   alembic upgrade head
   ```
4. **Seed synthetic development/QA data (optional):**
   ```bash
   python -m app.database.seed --profile qa --apply --test-accounts
   ```
5. **Start the backend server:**
   ```bash
   uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload
   ```
   API docs are available at `http://127.0.0.1:8000/docs`.

---

## Running Tests
```bash
pytest -q
```
