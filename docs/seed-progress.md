# Shared test-account update — 2026-12-08

This update supersedes the historical v2 report below.

- Seed version 3 adds opt-in `--test-accounts`, with 22 shared Gmail alias identities across Patient, Doctor, Pharmacist, Lab Staff, Admin, and Super Admin roles.
- The named accounts were provisioned in the dedicated Firebase project `project-medilink-a22e7`. Existing unrelated identities were preserved. Passwords are in a restricted local file outside the repository; the checked-in manifest contains UID/email only.
- Real Firebase email/password authentication succeeded for all 22 accounts. The local `/api/v1/me` check returned 200 with the intended role for 17 active accounts, and expected 403 for five locally suspended accounts.
- Version-3 shared QA apply: 16,642 owned rows and 500 private files, with 56 automatic integrity/account checks passing. Standalone verification passed 93/93 checks. Reapply created zero rows and files after fixing an unordered medicine-catalogue query to return deterministic IDs.
- Final focused PostgreSQL/seed suite: 59 passed. Full backend run before the catalogue-order fix: 543 passed, 463 skipped, two previously reproduced baseline failures, and 375 subtests passed. The final focused suite includes a stable-catalogue-order regression assertion.
- Lint and whitespace checks passed.
- The actual frontend at localhost:4200 is available and configured for the same Firebase project. The login form was opened, but manual credential entry is pending; no completed browser login, role navigation, cross-account UI data check, email inbox delivery, or privileged MFA flow is claimed.
- Doctor/professional test states have matching synthetic verification applications/history except not-submitted. Pharmacy A/B and Laboratory A/B have separate valid organization memberships; lab reports and extra dispensing history are distributed across those organizations.
- A fresh migrated database/storage is required for shared account setup. Version-2 manifests and attempts to rebind existing non-owned users are refused.
- The isolated version-3 QA database and private storage are retained for the pending browser check. Earlier scratch databases are preserved. Newly provisioned Firebase test users are retained for team reuse.
- See [shared-test-accounts.md](shared-test-accounts.md) for the developer commands and operator provisioning boundaries.

---

# Historical v2 implementation and verification

## Branch and baseline

- Feature branch: `feature/local-seed-improvements`.
- Base commit: `86a97a5234689c99e1516b48ba102462570d968e`.
- Read-only GitHub check on 2026-12-08 confirmed `develop` still points to the same commit.
- No schema migration was needed; existing tables and constraints support the seeded journeys.
- GitHub, Jira, and Firebase were not modified.

## Implemented

- Unified `python -m app.database.seed` CLI for demo and QA apply, dry-run, verify, guarded reset preview/confirmation, profile/scenario listing, account mapping, reference date, JSON, and verbose output.
- Local target and Alembic-head checks, a transaction-scoped advisory lock, deterministic namespaced identifiers, row/file ownership snapshots, collision protection, and safe child-before-parent cleanup planning.
- Demo and QA profiles with linked identities, organizations, applications, consultations, grants/categories, prescriptions, schedules/occurrences/logs, reports, laboratory requests and report identities, measurements, vaccination, notifications, history, documents, OCR examples, pharmacy history, and templates.
- Active empty-state patient `998` plus suspended patient `999`; the verifier confirms that the active patient has no patient-linked rows.
- Private deterministic document fixtures with SHA-256 metadata and storage files; dry-run generates files only in a temporary directory and leaves the configured storage path untouched.
- Seed version 2 refuses an old version-1 ownership manifest so changed profile composition cannot be mistaken for an already-applied dataset.
- Setup, QA scenario, schema coverage, and progress documentation. Existing focused seed commands remain available for compatibility.

## Profile verification on PostgreSQL 17.12

All databases below were created solely for this goal in the isolated local PostgreSQL container. The reference date was 2026-12-08.

| Profile | Owned rows created | Existing compatible rows | Private files | Verification |
| --- | ---: | ---: | ---: | --- |
| Demo v2 | 772 | 48 | 35 | 71/71 passed |
| QA v2 | 16,584 | 1,188 | 500 | 71/71 passed |

- Reapplying both profiles created zero rows and zero files; automatic profile verification passed.
- Standalone verification passed for both profiles, including exact ownership snapshots, immutable rows, linked records, the active empty patient, and private file hashes.
- A fresh migrated empty-database dry-run planned 772 rows but wrote none. Afterward, `users`, `organizations`, and `documents` each remained at 0; the configured private directory remained absent.
- QA reset preview was non-destructive. Confirmed reset refused before deleting anything because 200 report identities and 79 verification decisions are append-only. A subsequent QA verification still passed 71/71.
- PostgreSQL regression test `test_seed_lab_reports_postgres.py` passed; it checks lab source/organization/request/report-identity linkage, used/expired/revoked history, and repeat-run idempotence.

## Automated checks

- Seed unit and CLI suite before PostgreSQL-backed tests: **32 passed, 3 skipped**.
- Focused seed and PostgreSQL suite with a dedicated migrated database: **51 passed**.
- Ruff on seed code and tests: passed.
- Full backend suite on a separate clean migrated PostgreSQL database: **535 passed, 463 skipped, 2 failed, 375 subtests passed**.
- The two failures also reproduce on the clean baseline commit `86a97a5234689c99e1516b48ba102462570d968e`:
  - `test_ml215_route_session_coverage.py::RequestAwareRouteCoverageTests::test_all_runtime_operations_are_in_openapi_and_use_request_sessions` expects `GET /health/database` in its request-session operation set.
  - `test_operations.py::RouteTests::test_all_six_routes_registered` expects six operations routes; the baseline exposes seven.
- Most full-suite skips require module-specific PostgreSQL test URLs or the external FHIR validator JAR. They are not represented as passing tests.

## Coverage boundaries and remaining work

- The database metadata has 51 tables; these profiles own rows in 36. The other 15 and the reason for leaving them to migrations or real application/worker actions are listed in [seed-coverage.md](seed-coverage.md).
- Module-only subsets and custom scale overrides are not implemented: the profiles currently seed complete connected datasets at the documented fixed demo/QA sizes. This is intentional to avoid incomplete clinical relationships, but it remains a configurability limitation.
- Synthetic database UIDs are not Firebase accounts. No password, live token, Firebase user, or MFA setup is created. Optional account mapping only links journeys to existing local UIDs.
- The frontend checkout was a starter shell, so no browser E2E or sign-in workflow is claimed. OCR, reminder delivery, backups, and asynchronous workers are not run by the seeder; the generated rows show data states only. Dispensing routes remain placeholders.
- Linux and Windows setup commands are documented but were not exercised; the local verification used macOS, Python 3.13.13, and PostgreSQL 17.12. Local PostgreSQL 18 initialization could not start because macOS could not allocate its shared-memory segment; no system settings were changed.
- The completed changes are recorded in one local commit on the designated feature branch. No push, remote branch, pull request, Jira, or Firebase write was made.

## Test data cleanup

Demo and QA synthetic records and files were written only to the dedicated goal-v2 databases and private directories named `seed_demo_goalv2_20261208`, `seed_qa_goalv2_20261208`, and their `v2-demo`/`v2-qa` directories. The dry-run and full-suite databases were also separate. All five databases created in this final run and the `v2-demo`, `v2-qa`, and `full-suite` private directories have been removed; the strict dry-run directories were never created. Earlier scratch databases, their storage, and the isolated PostgreSQL container were not touched.
