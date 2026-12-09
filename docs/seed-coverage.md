# Current shared-account coverage

The version-3 shared-account update and real Firebase authentication results are recorded in [seed-progress.md](seed-progress.md). The new frontend checkout has a functioning login form at localhost:4200. Browser login and inbox/MFA checks are still pending. The separate opt-in operator provisioner writes the requested test identities to Firebase; the local seed CLI itself performs no Firebase writes. The matrix below records the earlier dataset/API coverage and its historical boundaries.

## Dataset coverage and verification evidence

This matrix separates generated data from evidence that a backend workflow was exercised.

| Area | Seed support | Verification evidence | Boundary |
| --- | --- | --- | --- |
| CLI/safety | demo and qa profiles; local-only target checks; exact Alembic-head check; read-only dry-run; verify; ownership manifest; guarded reset; advisory transaction lock | test_seed_cli, test_seed_preflight, test_seed_migrations, test_seed_ownership; fresh DB dry-run left users, organizations, documents, and configured storage absent | Reset refuses before deletion if append-only history is owned |
| Repeatability/identity | Deterministic IDs; shared role foundation; six roles; professional profiles and status examples; active empty-state patient and suspended patient | test_seed_accounts, test_seed_demo_transaction, test_repeatable_records_and_patient_links; demo/qa reapply created zero rows and files | Database identities are not Firebase accounts |
| Verification/organizations | Pending/approved/rejected/more-info/suspended examples, organizations, memberships, evidence files | test_synthetic_pharmacy_and_laboratory_staff_memberships and test_staff_memberships_pass_the_real_authorization_guard; QA profile verification | Decision history is append-only; role assignment is not authentication |
| Patient/doctor journey | Patient, doctor, grants/categories, consultations, and clinical history | test_doctor_queue_and_consultation_use_seeded_grant; test_patient_and_doctor_can_read_seeded_measurements; test_clinical_and_medication_records_form_a_connected_journey | Tests use synthetic identities; no live login/browser E2E |
| Prescription/medicine | Catalogue, prescriptions/items/templates, patient draft, and OCR examples | test_patient_can_find_medicine_and_download_report; test_reference_multi_item_patient_source_and_adherence_fixture; test_failed_ocr_fixture_keeps_private_original_and_patient_draft | OCR worker execution and doctor approval are not simulated |
| Medication/reminders | Schedules, schedule times, dose occurrences/logs, notification records with historical/upcoming examples | Profile integrity checks and synthetic PostgreSQL workflow fixtures | No claim that reminders were delivered or workers ran |
| Pharmacy/dispensing | Share and historical dispensing examples | Seed linkage/integrity checks | Dispensing router is a placeholder; no end-to-end dispensing API is claimed |
| Laboratory/reports | Used, expired, and revoked upload request history; immutable report identities; linked lab-sourced reports; private synthetic PNG/JPEG/PDF files | test_seed_lab_reports_postgres; test_patient_can_issue_lab_request_resolvable_by_seeded_lab_staff; report owner/denial assertions in test_patient_can_find_medicine_and_download_report | Create an active request through the API to test resolution; no usable bearer token is seeded. No browser workflow is claimed |
| Measurements/vaccinations | Multiple measurements, histories, and vaccinations with varied dates | test_patient_and_doctor_can_read_seeded_measurements; profile integrity checks | Vaccination is database-level where no API exists |
| Pagination/search/boundaries | QA volume: 100 patients, 500 medicines, 2,000 measurements; varied status and date | Profile counts plus deterministic verify checks | Endpoint-specific search, sorting, and pagination need the endpoint contract |
| Documents | Deterministic valid PNG/JPEG/PDF; SHA-256 metadata; owner-restricted storage; malformed files kept in memory | test_seed_assets; QA file hashes; report owner/denial PostgreSQL tests | Negative files are not persisted by profiles |
| Authentication/authorization | Synthetic UIDs, role assignments, approval/grant relationships | API tests use identity overrides; patient ownership and organization guards exercised | No Firebase writes, live token verification, MFA, or frontend E2E |
| Reset/retention | Manifest-owned row/file snapshots; modified-data refusal; FK-safe deletion order | test_seed_ownership; QA preview showed 16,584 rows/500 files; reset refused before deletion for 200 immutable report identities and 79 append-only verification decisions; QA still passed 71/71 checks | Use a new dedicated DB for a clean profile |

## Database table audit

The PostgreSQL metadata contains 51 tables. The demo and QA manifests own rows in 36 tables. The remaining tables are intentionally left to migrations or real application/worker flows:

| Table | Why it is not populated by the seeder | Coverage / follow-up |
| --- | --- | --- |
| roles | Shared role catalogue is supplied by the migration foundation. | Seed preflight and role-resolution tests. |
| audit_events | Audit evidence must reflect actual operations and request context. | Existing audited API tests; no fabricated events. |
| account_support_decision_reasons | Requires an account-support decision and linked audit event. | Exercise through the corresponding admin workflow when implemented. |
| prescription_template_history | Append-only snapshots must be produced by actual template edits. | Existing template versioning tests; do not synthesize disconnected history. |
| medication_schedule_status_changes | Must match real schedule transitions and their actor/reason. | Use schedule lifecycle API tests; not generated as detached history. |
| prescription_lifecycle_events | Must match prescription state transitions. | Use prescription lifecycle API tests. |
| prescription_reviews | Must match a valid review/action workflow. | Use prescription review API tests. |
| record_corrections | Must link to a valid correction operation and retained history. | Use record-correction API tests. |
| api_idempotency_records | Short-lived operational request state. | Exercise through idempotent API calls. |
| request_rate_limits | Runtime rate-limit state, not sample business data. | Exercise with rate-limit tests. |
| job_runs | Represents real worker execution. | No worker execution is claimed by this seeder. |
| job_retry_requests | Must be created by real failed/retried jobs and retain linked reasons. | Exercise through the worker retry flow when configured. |
| backup_runs | Must record an actual backup attempt/result. | No backup job is run by this seeder. |
| integration_clients | Contains integration identities/secrets. | No integration credentials are created or stored. |
| integration_submissions | Must be linked to real client submissions and their processing result. | Exercise through integration API tests when configured. |

User-visible lab flows are represented with linked `lab_upload_requests` and immutable `report_identities`; the demo profile contains used, expired, and revoked requests. An active bearer token is never seeded. Create an active request through the API when testing resolution.

## Executed local evidence

On fresh databases in an isolated local PostgreSQL 17.12 container:

- The full profile totals, dry-run, reset, and test results are recorded in [seed-progress.md](seed-progress.md).

The full backend suite result is recorded in [seed-progress.md](seed-progress.md).

## Frontend and external services

This work is local-only. It made no GitHub or Jira writes and no Firebase writes. The separately inspected frontend was a starter shell without completed MediLink workflow pages, so the seed cannot be described as a browser end-to-end demo. Continue API-level verification until a functional client is available.
