# MediLink QA seed scenario guide

For real Firebase login aliases, use the [shared 22-account setup](shared-test-accounts.md). The synthetic UID matrix below describes the default mode without `--test-accounts`.

This guide maps the synthetic demo and QA profiles to reproducible backend scenarios. The seeder creates database identities and private files only; it does not create Firebase accounts, passwords, sessions, tokens, or frontend pages.

For setup, commands, reset behavior, and troubleshooting, see [seed-setup.md](seed-setup.md). Use a dedicated migrated local PostgreSQL database and private upload directory.

## Synthetic account matrix

Addresses below use the reserved example.invalid domain and are not sign-in credentials. Generated profile identities use deterministic UIDs of the form seed:<profile>:<role>:<index>. The shared foundation also contains legacy synthetic:ml26 identities. No password is stored or provided.

| Account identifier | Example email | Role / verification | Status | Relationships | Data and expected access |
| --- | --- | --- | --- | --- | --- |
| seed.qa.patient.001 | seed.qa.patient.001@example.invalid | Patient; no professional verification | Active | Linked to a synthetic doctor by grant and consultation | Own history, prescriptions, medication, reports, measurements, vaccinations, and notifications; must not read another patient’s data. |
| seed.qa.patient.998 | seed.qa.patient.998@example.invalid | Patient; empty-state fixture | Active | Outside the normal cohort; no patient-linked clinical rows | Use for active patient empty-state and zero-result checks. |
| seed.qa.patient.999 | seed.qa.patient.999@example.invalid | Patient; restricted negative fixture | Suspended | Outside normal cohort | Use for suspended-account handling; it must not be treated as an active patient. |
| seed.qa.doctor.003 | seed.qa.doctor.003@example.invalid | Doctor; approved | Active | Synthetic clinic/hospital membership and patient grants | Assigned synthetic journeys and doctor-authored prescriptions/templates; access still requires current grant categories and ownership. |
| seed.qa.pharmacist.003 | seed.qa.pharmacist.003@example.invalid | Pharmacist; approved | Active | Synthetic pharmacy membership | Share and dispensing history. A revoked/expired share is not active permission. The dispensing API is a placeholder in this checkout. |
| seed.qa.lab_staff.003 | seed.qa.lab_staff.003@example.invalid | Lab staff; approved | Active | Synthetic laboratory membership | Lab upload request and report fixtures; authorization depends on the current organization membership and request state. |
| seed.qa.admin.001 | seed.qa.admin.001@example.invalid | Admin role; not a professional account | Active | Synthetic platform reviewer | Pending, approved, rejected, more-info, and suspended verification examples; actions still require the implemented admin authorization rules. |
| seed.qa.super_admin.001 | seed.qa.super_admin.001@example.invalid | Super-admin role | Active | Synthetic platform role | Local role-boundary checks. A super-admin role alone does not satisfy a separate admin-assignment check where required. |

The pharmacist/lab staff examples use a deterministic cycle of pending, suspended, approved, rejected, and more-information-requested profile states. Account states cycle among pending, suspended, and active. Doctors are approved. Memberships are approved only for approved professionals; otherwise they remain pending. The profile also creates one suspended patient outside the normal patient cohort.

Legacy shared examples may not have the profile-specific email shown above. Never infer that a seeded email or UID can authenticate. For interactive tests, prepare a dedicated test Firebase account separately and ensure its UID already exists locally with the required role and profile.

## Scenario matrix

| ID / Jira reference | Module and objective | Account | Preconditions and profile | Test data / steps | Expected result | Class / reset |
| --- | --- | --- | --- | --- | --- | --- |
| QA-01 / ML-123 | Patient-doctor consultation and consent | Patient + approved doctor | demo or qa; migrations current | Use linked grant/consultation; inspect categories and expiry; exercise the available doctor queue/consultation APIs. | Only granted categories and the intended patient are visible; expired/revoked grants do not authorize access. | Positive and negative; fresh profile DB for reset. |
| QA-02 / ML-123 | Prescription and medication history | Patient + doctor | demo or qa | Follow prescription items to schedule, occurrences, and logs; inspect taken, skipped, unanswered/unreported, and upcoming examples where present. | Rows remain linked to the intended patient; schedule/history is preserved. No production reminder delivery is simulated. | Positive; fresh DB for reset. |
| QA-03 / ML-26 | Professional-verification review states | Admin + professional roles | demo or qa | Inspect pending, approved, rejected, more-info-requested, and suspended applications with synthetic evidence documents. | Status fixtures are data, not proof of authorization; use actual admin API/guard checks. Decisions are append-only. | Positive and negative; complete reset can be blocked. |
| QA-04 | Organization membership authorization | Pharmacist or lab staff | qa recommended | Compare approved, pending, and suspended profiles/memberships; request data from a different organization. | Only the implemented guard’s active authorized membership should pass. PostgreSQL tests exercise the membership guard. | Negative boundary; fresh DB for reset. |
| QA-05 | Lab upload request and report | Patient + lab staff + doctor | demo or qa | Inspect seeded used, expired, and revoked request history and report identities. For resolution, create a fresh active request through the patient API, resolve it as linked lab staff, then inspect report ownership and file access. | Report identity, laboratory, patient, and used request remain linked; expired/revoked requests cannot be resolved; unrelated patient is denied. No usable request token is seeded. | Positive and negative; fresh DB for reset. |
| QA-06 | Private documents and file validation | Owner, granted doctor, unrelated patient | demo or qa | Download report through an existing API; compare owner/granted access with unrelated access; inspect PNG/JPEG/PDF fixtures. | Authorized access returns the private file; unrelated access is denied. Malformed MIME/truncated files are tested in memory. | Positive and negative; new DB/storage for reset. |
| QA-07 | OCR retry/review fixture | Patient + doctor | qa recommended | Inspect a failed OCR job and separate patient-added draft; verify source/document links and only the implemented review actions. | The fixture represents a failure and a draft; it does not run OCR or imply doctor approval. | Error/draft state; fresh DB for reset. |
| QA-08 | Pharmacy share and dispensing history | Patient + pharmacist | demo or qa | Inspect active/expired/revoked share examples and partial-dispensing history; call only implemented endpoints. | Revoked/expired shares cannot authorize current access. Dispensing router is a placeholder, so no completed dispensing workflow is claimed. | Negative/historical; fresh DB for reset. |
| QA-09 | Measurements, vaccination, and history | Patient + doctor | demo or qa | Read linked measurements/weight history and inspect vaccination dates; use filters/sorts only where documented by an endpoint. | Patient and authorized doctor see linked data; another patient is denied. Vaccination is database-level coverage where no endpoint exists. | Positive and negative ownership; fresh DB. |
| QA-10 | Pagination, search, filters, sorting, empty states | Patient, doctor, admin | qa recommended | Use 100 patients, 500 medicines, and 2,000 measurements; exercise supported list parameters and compare with a newly migrated empty DB. | Page boundaries/filtering match each endpoint contract. Seed volume cannot certify unsupported endpoint behavior. | Positive/boundary/empty; new DB for empty state. |
| QA-11 | Duplicate seed requests, retry, concurrency | Local operator | Any profile; isolated local DB | Run dry-run, apply, verify, and apply again; optionally launch two identical apply processes using the same target. | Stable IDs and advisory transaction lock prevent duplicate seed records. This applies to the seed CLI, not every application write. | Positive/retry; fresh DB/storage. |
| QA-12 | Patient ownership and grant boundaries | Patient A, patient B, doctor with/without grant | qa recommended | Attempt another patient’s reads; compare active, expired, and revoked grants/categories through available endpoints/tests. | Ownership and current grants determine access; a seeded relationship is not blanket permission. | Negative; use separate synthetic identities. |
| QA-13 | Admin/super-admin boundary and audit | Admin + super admin | qa | Inspect role assignments and use role-specific admin API tests; check admin assignment separately where required. | Super-admin role alone does not satisfy an explicit admin-assignment guard; privileged activity is audited by implemented APIs. | Positive and negative; fresh DB. |
| QA-14 | Dashboard/operational summaries | Patient, doctor, admin | qa | Compare existing backend summary endpoints against seeded counts and documented scope. | Counts match endpoint contract. This backend checkout has no completed browser dashboard. | Positive; no UI E2E claim. |

## Recommended automated checks

~~~sh
pytest -q tests/test_seed_accounts.py tests/test_seed_assets.py tests/test_seed_cli.py tests/test_seed_demo_transaction.py tests/test_seed_lab_reports_postgres.py tests/test_seed_migrations.py tests/test_seed_ownership.py tests/test_seed_preflight.py tests/test_synthetic_journeys_postgres.py
~~~

PostgreSQL tests require DEMO_SEED_TEST_DATABASE_URL to point to a dedicated migrated database with the role/identity foundation. Tests use synthetic identities and temporary storage. Identity verification is mocked or provided by fixtures; live Firebase login and MFA are not covered.

## Safety and reset notes

- Use synthetic values only. Never copy real patient data, passwords, tokens, or service-account keys into a seed file.
- Synthetic .invalid emails and UIDs are not credentials.
- Test ownership, current grants/categories, organization membership, role, account status, and professional verification separately.
- Reset preview lists owned rows/files. If append-only decisions exist, confirmed reset is refused before deletion. Create a new disposable DB and private directory for a fully clean profile.
- Do not run unrelated test suites concurrently against one database. The seed lock coordinates seed commands, not arbitrary application tests.

## Configurable UAT calendar

For a fresh, dedicated local database and private storage directory, add `--uat-calendar`
to the seed command. The medication window defaults to two days; use `--calendar-days 14`
for a two-week run of daily medication occurrences. Select the local calendar date explicitly,
for example:

~~~sh
python -m app.database.seed --profile qa --reference-date 2026-12-16 --uat-calendar --calendar-days 14 --apply --json
python -m app.database.seed --profile qa --verify --json
~~~

Each normal profile patient receives an 08:00 Asia/Colombo medication occurrence on every
configured day, plus two separate synthetic vaccination due-date examples on the first two
calendar days. Empty and suspended negative-test accounts remain outside this cohort. Existing
historical fixtures are preserved. Today's dose status uses the current local clock. Other
reference dates use a 12:00 UTC snapshot. The schedule ends at the start of the local day
after the final medication occurrence. The supported medication window is 1–90 days.

The calendar option, duration, and reference date are fixed for the lifetime of that seeded
profile. Reapplying the same options is safe. To change the date or duration, create a fresh
local database and storage directory. The command refuses to change calendar mode, date, or
duration on an existing profile. Never target a shared or production database.

Run `--verify` before exercising write flows or workers. Seed ownership verification
also checks stored row snapshots, so normal application writes or worker changes can
make that verification fail afterwards. Calendar checks during seed verification
confirm the expected patient links, dose times and vaccination dates. Start the
reminder workers and inspect the intended account in the UI for current status and
notification behavior. The vaccination worker only queues reminders for the
selected due date and does not guarantee external delivery.
