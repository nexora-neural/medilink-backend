# Audit events

`audit_events` is an append-only evidence table. The database migration installs a PostgreSQL trigger that rejects `UPDATE`, `DELETE`, and `TRUNCATE`; application code may only add events. The project currently has no retention cleanup job, and no hard-delete policy should be assumed. Capacity must be monitored because these records are retained.

## Request events

The request-ID middleware ensures one `api.request` event for every `/api/v1` request, FHIR export request and application health route (`/health` and `/health/database`). Unmatched paths under those API scopes are audited without their raw path. The event stores the route template, HTTP method, status, request ID, and a resolved local user or integration-client ID when available. It never reads or stores request bodies, response bodies, query values, headers, bearer tokens, file names, or raw path parameters. Outcomes are `success`, `denied` for 401/403 or an explicitly signalled concealed denial, and `failed` for other error responses.

For requests that use the request-aware SQLAlchemy session, the session adds the request event before commit, so a business write and its request evidence commit or roll back together. For requests that do not commit through that session, middleware writes the event after the response in a short transaction. If that separate audit write is unavailable, the application logs only the request ID and returns a sanitized 503. The transaction-coupled path fails the business commit if the audit insert fails. The audit hook records the declared route status or an explicit status/outcome set by a denial handler at commit time; dynamic response/serialization failures after a successful commit still need route-level handling and must not be treated as evidence that the business transaction rolled back. An ambiguous commit is resolved by checking for the already-persisted request event before middleware retries, preventing a duplicate request event. Coverage is in `tests/test_audit_service.py` and `tests/test_ml215_request_audit_postgres.py`.

Clinical-record authorization checks that deliberately conceal a denial with a
404 set an internal request flag, so their audit outcome is `denied` without
changing the public response. A genuinely absent clinical record remains
`failed`. The same distinction is applied to document metadata/content access
when a found document is not authorized, and to prescription review when the
prescription exists but the actor lacks visibility. Prescription confirmation
also distinguishes a different patient's record, and PDF export signals a
concealed visibility denial. Other concealed routes must
signal denial explicitly before their 404 can be distinguished by request auditing.
Medication patient ownership and doctor grant denials also signal `denied`;
absent schedule and occurrence records continue to be recorded as `failed`.
FHIR export authorization checks signal concealed denials in the same way;
unavailable or non-exportable resources retain their existing `failed` outcome.

## Business events

For a state-changing operation, call `app.modules.audit.service.append_event` with the same `AsyncSession` and before committing the business transaction. This keeps the state change and its audit event atomic. Use stable action names, resource type and ID, actor identity, outcome, and request ID. Only the keys listed in `SAFE_METADATA_KEYS` are accepted; free-form reasons, clinical details, credentials, and request payloads must stay out of audit metadata.

Worker and backup code should write their attempt evidence with the state transition it describes. The dose-occurrence poll records one `dose_occurrence.worker_processed` event per pass, including idle passes; a successful pass and its success evidence commit together, while a failed pass is rolled back and followed by a sanitized failure event. If the audit store is unavailable, the pass is not processed and the worker logs a fixed message without exception details. If the connection reports an error after a successful commit, the worker checks for its success event before appending failure evidence, avoiding contradictory outcomes for one request ID. Backup runs use `record_job_attempt` and `record_backup_run` with the corresponding run-status transaction. These events include status/attempt metadata only, never job payloads, backup contents, or error text. At the current two-second dose-worker polling interval, one continuously running worker can produce up to 43,200 pass events per day; capacity monitoring and retention policy remain operational responsibilities.

## History and corrections

There is no audit-event read, update, or delete API. Existing clinical history routers do not expose edit or physical-delete operations. Corrections must be represented as a new linked/superseding record with its reason, preserving the original clinical values. The correction workflow must not put the reason or clinical content in audit metadata.
