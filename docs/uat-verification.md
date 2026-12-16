# Local UAT verification

Use a dedicated migrated PostgreSQL database, private storage directory, and unique
loopback ports. Set up Redis, Celery Beat, the reminder worker, and the OCR worker
using [the worker guide](reminder-workers.md). Use synthetic identities and data.
See [the seed guide](seed-qa-guide.md) for the configurable medication calendar (two days by default).

## Audit and worker checks

Run the PostgreSQL tests with separate disposable database URLs as described in the
test files. In particular, `ML215_TEST_DATABASE_URL` enables
`tests/test_ml215_request_audit_postgres.py`. The database health operation is
`/api/v1/health/database`; `/health` is the process health endpoint. The
[ML-215 inventory](ml-215-api-inventory.md) is checked against the OpenAPI operations.

For the calendar, seed and verify first, then run the workers. Check both dates in
a normal patient account, compare the schedule and occurrence IDs after repeated
worker passes, and check vaccination reminders for the selected due date. The
calendar does not refresh itself on subsequent days.

## Role journeys

Use separate synthetic accounts and check persisted state after each write.

| Role | Check |
| --- | --- |
| Patient | Add a measurement, grant a verified doctor selected categories and consultation permission, create a lab upload request, then revoke it. |
| Doctor | Open the granted patient and verify that ungranted categories and revoked or expired grants remain inaccessible. |
| Lab staff | Resolve the patient-shared request for the selected laboratory; verify the revoked token is unavailable. |
| Pharmacist | Claim a valid prescription share in the assigned pharmacy; check expired or revoked shares cannot authorize access. |
| Admin | Review a synthetic professional application and check the resulting decision and audit history. |
| Super admin | Check platform operations and verify that a super-admin role alone cannot bypass explicit admin assignment checks. |

Use the existing PostgreSQL workflow suites for automated positive and denial cases,
including access grants, consultations, dispensing, lab requests, verification and
reminder health. Browser coverage depends on the available UI and configured
synthetic identities. A seeded record alone does not prove a write workflow.

## Authentication and deployment

The Firebase Auth emulator can verify reset-code handling and old/new password
behavior using disposable accounts. Real email delivery, action-link configuration
and deployed UAT settings require a separately approved test environment and inbox.
Do not place passwords, tokens, reset links or patient data in the repository.

## Local verification evidence

The backend checks were run against fresh, migrated PostgreSQL databases with
synthetic data. The ML-215 request-audit suite passed all 11 tests, including the
authenticated and unauthenticated operation sweeps. Calendar tests and seed
replays passed for the demo and QA profiles. The two-day fixtures covered 5 demo
patients and 100 QA patients. Repeated medication and vaccination worker passes
converged without duplicate occurrences.

The local role workflow regression suites covered patient access grants,
consultations, clinical records and corrections, prescription review and OCR,
lab upload requests, measurements, vaccination security, verification decisions,
FHIR exports, reports, notifications and organization concurrency. One seed lab
test was skipped because its optional test configuration was absent.

In the local browser, a synthetic patient created a prescription share, a
synthetic pharmacist claimed it, and the patient confirmed and revoked access.
The local Firebase Auth emulator accepted a synthetic password reset and the
new password, and rejected the old password and reuse of the reset code.
Disposable services and data were removed after verification. These checks do
not establish live email delivery or the state of the deployed UAT environment.
