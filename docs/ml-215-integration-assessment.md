# ML-215 integration assessment — 2026-12-04

## Current checkout

- Repository: `nexora-neural/medilink-backend`.
- Worktree: `/private/tmp/medilink-ml215`.
- Branch: `feature/security-audit-integration`.
- Base: latest verified backend `develop`, commit `490bfffbf9e0516c67414708ff559c3267ddf569` (PR #103 / ML-176 merge).
- The ML-215 changes are committed and pushed on `feature/security-audit-integration`; GitHub PR [#106](https://github.com/nexora-neural/medilink-backend/pull/106) is open for review and has not been merged. The worktree is clean and the branch head matches its remote tracking branch. Existing work was preserved through the develop integration; the safety snapshot is retained.
- `alembic heads` reports one head, `ml176_merge_evidence_heads`. No new ML-215 migration was required. A fresh disposable database migrated to that head successfully.
- Runtime OpenAPI has 137 method/path operations. The local inventory contains 137 unique rows, and the PostgreSQL inventory test asserts an exact set match.
- ML-126 vaccination, ML-156 prescription sharing, and ML-169 dispensing implementations are present in the integrated develop code and were exercised with their relevant suites.

## Implementation covered by the local diff

The request-aware SQLAlchemy session now adds a low-detail `api.request` event to the same transaction before a business transaction commits. The commit hook records completion on the request so response middleware does not append a duplicate. The middleware remains responsible for denied, invalid, unmatched, and other requests that did not commit through that session. When request-audit persistence fails, the response is sanitized; state-changing transactions using the request-aware session roll back with the audit event.

Audit metadata is limited to method, internal route template, status, actor identifiers, outcome, and request ID. Request bodies, query values, credentials, headers, and clinical contents are not copied into audit metadata. Audit append checks request ID before a retry so an ambiguous commit does not create a duplicate request event when the original event is already visible.

The local changes also add concealed-denial evidence in selected clinical, prescription, document, FHIR, template, and worker paths; update the audit event documentation and reference OpenAPI; add the 137-operation security inventory; and add request, client, worker, hidden-denial, upload-reconciliation, and request-session architecture regression coverage.

During integrated verification, the ML-172 template response builder was found returning a prescription-input schema where a template-item schema is required. That produced a 500 on create. The local builder now serializes with `TemplateItemRead`; the request schema continues to accept the existing `suggested_reminder_times` field without storing or returning it.

## Verification performed

All test records used synthetic identities and data.

- `tests/test_ml215_request_audit_postgres.py`, `tests/test_ml215_client_audit_postgres.py`, `tests/test_ml215_dose_worker_audit.py`, `tests/test_ml215_hidden_denial_audit.py`, vaccination history/security PostgreSQL tests, ML-156 sharing tests, ML-169 dispensing tests, and backup unit suites: **89 passed, 1 skipped, 43 subtests passed**. The skip was the ML-126 independent-connection concurrency case; it was then run through the dedicated disposable-database runner.
- `scripts/verify_ml126_postgres.py`: **35 passed, 30 subtests passed**, including the committed independent-connection correction race. The runner removed its temporary database.
- `tests/test_ml170_dose_occurrences_postgres.py`: **12 passed**, including its separate-database concurrency coverage.
- Audit, document privacy, template, prescription review, and verification regression files: **64 passed, 55 subtests passed**.
- `scripts/verify_ml172_postgres.py`: **38 passed, 98 subtests passed** on a freshly migrated database. The runner removed its temporary database.
- `tests/test_ml192_backup_restore_integration_postgres.py`: **1 passed** against separate disposable source and restore databases. It verified backup contents, revoked-grant behavior after restore, private document access, and a successful `backup.restore_check` audit record. Both test databases were dropped; its temporary file directory was cleaned by the test.
- After adding the document upload/filesystem failure regression, `tests.test_ml215_request_audit_postgres`: **8 passed** on a fresh PostgreSQL 17 database migrated from empty. The new case confirms a successful upload stores the document, `document.upload`, and correlated `api.request` evidence; an injected request-audit commit failure stores no document/business event, returns a failed request event, leaves an orphan file, and the offline reconciler quarantines it. The test uses a temporary filesystem and synthetic PDF only.
- `tests.test_ml215_route_session_coverage`: **1 passed**. It compares the flattened runtime route tree to all 137 OpenAPI operations and confirms 134 operations use the request-aware session; only the three read-only health endpoints are exempt. This guards the commit-coupled audit path against future routes accidentally bypassing it.
- The 137-operation PostgreSQL sweep verified a unique response request ID and one persisted request event for every unauthenticated operation, with no 5xx responses. It also checked the inventory against runtime OpenAPI.
- A fresh PostgreSQL 17 run of the authenticated no-body sweep verified all 137 OpenAPI operations: request event per response, route/method/status correlation, synthetic Firebase actor attribution where declared, no 5xx responses, no write request succeeded, and non-audit table row counts were unchanged. The separate unauthenticated sweep also passed.
- The authenticated sweep exposed a real mismatch on `GET /api/v1/admin/users`: the endpoint returned 403 while the transaction-coupled `api.request` event recorded 200/success. The account-support denial handler now supplies its known response status/outcome before committing the retained denial event, and the request-aware session hook uses those values. The 137-operation sweep then passed against a second fresh migrated database.
- The authenticated request audit test verified patient grant creation, doctor reads/writes, concealed denials after revocation, request/event correlation, and transactional rollback when request-audit persistence fails. The added vaccination create/version path verified correlated request and business events; an injected request-audit failure left no vaccination row and persisted a failed request event.
- After adding an ambiguous-commit worker regression and a route-log privacy test, the focused request/client/worker/hidden-denial/account-support/vaccination-service group passed **44 tests** on a fresh PostgreSQL 17 database migrated from empty. It includes route-specific success checks for the 13 operations that previously lacked authenticated PostgreSQL evidence: admin audit/jobs/membership reads and decision, doctor QR resolution/read, account/profile updates, verification upload, adherence, prescription discontinue/reissue and integration report correction. The tests check request ID, actor, status/outcome, correlated business audit for writes, and that a vaccination exception detail is not emitted to logs. No production or user data was used.
- On that same fresh database, the initial linked ML-126 vaccination, ML-156 sharing, and ML-169 dispensing run passed **52 tests and 40 subtests**, including independent-connection races, parallel claim/reversal, and quantity-capacity cases. A later rerun after adding ML-156/ML-169 request correlation assertions passed **53 tests and 40 subtests**.
- The linked ML-166 prescription-issue checks passed **51 tests and 22 subtests** across schema/service, PostgreSQL draft/issue, and separate-connection concurrency suites. They cover unverified-doctor, revoked-grant, ended-consultation, invalid/incomplete content, idempotent retry, and concurrent issue cases; the newly added denials assert the draft remains unchanged and no `prescription.issued` business event is created. Jira ML-166 remains in Idea because this local-only work did not change Jira.
- The worker tests now verify sanitized failure evidence and that an error reported after a committed success does not append a contradictory failed event for the same attempt/request ID. The worker's database-audit-unavailable case still cannot persist failure evidence while the audit store itself is unavailable; the pass logs only a fixed sanitized message and retries.
- Focused Ruff checks on the modified audit/session/test files passed. Python `compileall` and `git diff --check` passed.
- Repository-wide Ruff reports 15 findings in untouched idempotency, identity-enum, measurement, and older adherence-test files. Those files are outside the ML-215 diff; the modified Python files pass Ruff.
- Non-blocking test warnings include the configured pytest-asyncio loop-scope notice, Starlette's httpx TestClient deprecation, and SQLAlchemy transaction-deassociation warnings in passing concurrency cases.

### Final verification rerun

On 2026-12-04, the task-specific suites were rerun against the current working tree. Across the independent test groups, **300 tests passed with 174 subtests passed**:

- ML-215 request/client/worker/denial/support/vaccination checks: **44 passed**.
- ML-126/ML-156/ML-169 linked workflow checks: **53 passed, 40 subtests passed**.
- ML-166 prescription issue checks: **51 passed, 22 subtests passed**.
- ML-67 operations PostgreSQL checks: **10 passed**.
- Prescription OCR PostgreSQL and worker checks: **5 passed**.
- Backup runner, restore, scheduler, crypto, snapshot, and archive checks: **18 passed, 3 subtests passed**.
- ML-170 dose occurrence and separate-database concurrency checks: **12 passed**.
- ML-172 template/lifecycle/OCR-template checks: **38 passed, 98 subtests passed**.
- ML-192 backup/restore integration: **1 passed**, using a migrated synthetic source and an initially empty synthetic restore target. It verified restored access boundaries and `backup.restore_check` audit evidence.
- Audit, document privacy, prescription review, and verification unit/regression checks: **55 passed, 11 subtests passed**.
- ML-48 verification-admin PostgreSQL checks: **13 passed**.

Fresh PostgreSQL 17 databases were migrated from empty to `ml176_merge_evidence_heads` for the primary audit run, the two ML-170 test databases, the ML-172 test database, and the ML-192 source database. The ML-192 restore target was intentionally left empty for the restore flow. The local Alembic graph has one head and no ML-215 migration was needed. An earlier Ruff and `compileall` pass covered 49 changed Python files; the later request-session coverage test and changed request-audit test were checked with Ruff and `compileall` separately. `git diff --check` passed. Repository-wide Ruff still reports 15 findings in untouched files.

The ML-192 integration harness requires a Unix socket path under `/private/tmp`; a temporary local socket forwarder connected it to the disposable PostgreSQL container. The test passed, and the forwarder was stopped and removed afterward. All ML-215 disposable databases and their container were removed after verification. The unrelated `ml175-e2e-db` container was left running and untouched. Test identities, records, and documents were synthetic only.

## Remaining verification limits

The authenticated and unauthenticated 137-operation sweeps prove persisted request-event correlation and response status for every OpenAPI operation; the authenticated sweep also verifies Firebase actor attribution and no successful write/no non-audit table row-count change with empty synthetic requests. The architecture regression separately proves that all 134 database-backed operations depend on the transaction-coupled request session; three read-only health checks are exempt. These checks do not prove the complete authenticated role, ownership, organization, verification, grant, consultation, positive state-transition, no-mutation-under-valid-denial, retry or boundary matrix for every operation. The inventory maps all 137 handlers, dependencies, and current test references. Focused API/PostgreSQL suites verify the linked ML-126, ML-156, ML-169 workflows and the ML-166 issue cases; 13 previously untested operations now also have direct positive checks. However, the full actor/policy cross-product and valid-request denial/no-mutation evidence is still incomplete across the whole surface. All inventory rows remain partial where that evidence is missing, and the consolidated six-role matrix is tracked by ML-222.

The linked ML-126, ML-156, and ML-169 workflows pass their focused contract and PostgreSQL suites, including selected ownership, expiry/revocation, retry, history, rollback, and concurrency cases. This is selected workflow coverage, not proof of every actor/organization/category combination across every route. External Firebase identity and third-party services were mocked rather than exercised against live providers.

The dose worker writes an event for every successful two-second poll, including `result_count = 0`: up to 43,200 pass events per worker per day (15,768,000 per year) before failures. A read-only sample of 11 synthetic worker events averaged 216 bytes per PostgreSQL tuple, implying about 3.4 GB/year of raw tuple data per continuously running worker before indexes, page overhead, other audit events, and database growth. This is a rough sample, not a capacity benchmark. Jira ML-218's stated retention expectation is no hard-delete or cleanup job; storage provisioning and monitoring therefore need to account for retained growth. The worker now avoids contradictory success/failure events when a commit result is ambiguous, but failure evidence remains unavailable during a complete audit-store outage. Document upload writes its private file before the database transaction, so the filesystem and database cannot commit atomically: a failure after commit begins can leave an orphan or an ambiguous outcome. The new PostgreSQL regression verifies the known precommit failure path and quarantine reconciliation; operational reconciliation is still required for ambiguous outcomes. A source scan found that the vaccination route previously logged exception tracebacks; it now logs only the request ID, with a regression test proving the injected exception detail is absent from logs.

## PR readiness assessment

The branch is materially more reviewable: latest develop is integrated, the migration graph is single-headed, focused PostgreSQL and linked-workflow suites pass, the 137-operation inventory matches OpenAPI, request-audit transaction behavior has success/failure evidence, both authenticated and unauthenticated request-event sweeps pass, and the current 44-test audit/support/privacy regression run is green.

Do not describe ML-215 as Done or merge-ready yet. Authenticated route-specific authorization/denial/no-mutation evidence is still partial across the 137-operation surface; the full six-role matrix is separately tracked by ML-222. Local ML-166 prescription-issue scenarios now pass, but Jira still shows ML-166 in Idea, so its linked blocker has not been cleared there. ML-218/ML-222 remain downstream in Idea. The worker's ambiguous-commit evidence is now covered, but an audit-store outage necessarily prevents persistence of its own failure record, and capacity monitoring/provisioning for retained audit growth still needs operational evidence. The current tests support continued review but do not prove every acceptance criterion is complete.

No Jira status or comment was changed. GitHub PR #106 is open for review and has not been merged. The dedicated ML-215 PostgreSQL container was removed after verification; it contained only synthetic test data. The unrelated ML-175 E2E container was confirmed running and left untouched. The primary synthetic test database plus the dedicated ML-170, ML-172, and ML-192 databases, temporary backup files, and socket proxy artifacts were cleaned up.
