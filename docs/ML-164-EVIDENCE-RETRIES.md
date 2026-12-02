# ML-164: retry-safe patient prescription evidence

The patient-added prescription frontend can lose an upload response after the server commits a document. Re-uploading without a server-side replay record creates an unlinked duplicate. The existing patient-document POST now supports an optional `Idempotency-Key` (8–128 characters) for a patient's own original prescription evidence.

Authorization and file validation run before replay. The server hashes the actual file bytes and upload metadata, scopes the key to actor and patient, and takes the shared PostgreSQL transaction advisory lock. It records the successful DocumentRead response in `api_idempotency_records` in the same transaction as the document and upload audit. An identical retry returns the original document ID without writing a second file or audit event. Concurrent retries serialize. A changed file or filename with the same key returns HTTP 409 `IDEMPOTENCY_CONFLICT`. The key is rejected for laboratory, verification, replacement and correction contexts. Upload callers without a key retain their existing behavior.

No new database migration is required. The existing idempotency table must be installed by the normal migration chain. Apply/deploy this backend support before relying on the ML-164 frontend retry fix: an older backend ignores unknown headers and cannot provide this guarantee.

The frontend derives a stable opaque key from the signed-in patient ID, file name/type and SHA-256 of file bytes. Reselecting identical evidence after a reload uses the same key. It does not persist the file, token or filename to browser storage. A new patient gets a different key. Server-side request comparison remains authoritative.

## Verification

`tests/test_ml164_evidence_upload_postgres.py` covers a committed response lost to the caller, simultaneous retries, key/body mismatch, cross-patient replay denial, actor scoping, invalid keys and rollback/file cleanup. It uses disposable migrated PostgreSQL and real private-file writes. Authentication is overridden only in these focused database tests; browser integration verifies the normal authentication path separately.

To run against a dedicated disposable database, set `ML164_TEST_DATABASE_URL` and the backend `DB_HOST`, `DB_PORT`, `DB_NAME`, `DB_USER`, `DB_PASSWORD` to that same disposable database. Run migrations and then:

```
python -m pytest -q tests/test_ml164_evidence_upload_postgres.py
```

Do not point test-fixture seeding at a shared or production database. The delivered verification report records the broader frontend, backend and real Chromium checks, including Firebase Auth emulator sign-in and an intentionally truncated upload response after commit.
