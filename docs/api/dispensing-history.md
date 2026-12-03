# ML-169 dispensing and reversal history

Based on develop `f8801b2039db6c2e5463fb2dd66f514ca69bec88`.
Suggested branch: `feature/ml-169-dispensing-reversal-history`.

| Operation | Response | Permission |
| --- | --- | --- |
| POST /api/v1/dispensing-events | 201 DispenseDetail | Approved pharmacist, active pharmacy membership, confirmed live share bound to that pharmacist/pharmacy |
| GET /api/v1/me/dispensing-events | 200 DispenseHistoryPage | Approved pharmacist with active pharmacy membership; own events in current pharmacies only |
| GET /api/v1/patients/{patient_id}/dispensing-events | 200 DispenseDetailPage | Owning patient or verified doctor with current prescriptions category access |
| POST /api/v1/dispensing-events/{event_id}/reversal | 201 DispenseDetail | Original pharmacist with active membership in the original pharmacy |

Both writes require `Idempotency-Key` (8-128 characters). Inputs reject unknown
fields; unknown query parameters are rejected. Lists accept only `page` and
`page_size` (1-100, default 20) and sort by created_at/id descending.

## Saving

```json
{
  "share_id": "CONFIRMED_SHARE_UUID",
  "organization_id": "PHARMACY_UUID",
  "items": [
    {"prescription_item_id": "ITEM_UUID", "quantity": 2, "quantity_unit": "tablet"}
  ],
  "notes": "Optional dispensing note"
}
```

Prescription, share and prescription-item locks serialize competing writes and
lifecycle transitions. Account, role, verification, membership, pharmacy and
share state are checked from the database. Expiry is rechecked using the database
clock after waits and immediately before persistence. Only active, issued,
doctor-source orders qualify. No substitution or unit conversion is supported.
Items must belong to this prescription and match its units. Tablet/capsule counts
are positive integers; mL supports positive quantities to three decimal places.
At most 100 unique items are accepted. Quantities fit the existing numeric(12,3).
Net quantities subtract retained reversal events; overfill returns 409
QUANTITY_EXCEEDED. Full dispensing leaves the clinical course active.

## Reversal and history

Reversal accepts `{"reason":"Nonblank correction reason"}`. It copies every
original event item into a new inverse event linked by reversal_of_id. The
original event is retained. Reversals cannot themselves be reversed; a second
reversal using a fresh key returns 409 INVALID_STATE. Expired/revoked shares and
terminal prescription states do not prevent correcting an existing own event.
Replacement dispensing always requires a current confirmed share and active order.

Own history includes event/prescription references, organization, timestamp,
reversal linkage, reversal reason and quantities. Dispensing entries have a null
reason. The read never loads medicine or patient details and omits dispensing
notes. Patient/doctor history includes retained event fields, notes and reasons
through explicit response models. Inaccessible patient history is 404.
Private responses use no-store caching; internal request keys are never returned.

Event, items, business audit and persisted idempotency response commit together.
Failures roll back the request. Replay requires current authorization and returns
the original 201 body without another event/audit. Different payloads with the
same actor/operation/target/key return 409 IDEMPOTENCY_CONFLICT. Failed validation
does not consume the key. Notes/reasons are retained in event rows, not audit metadata.

## Files

Replace the four placeholders in `app/modules/dispensing/`: schemas.py,
repository.py, service.py and router.py. The existing API router already includes
dispensing. The existing tables and idempotency table are reused; no migration
is introduced. Add tests/test_ml169_dispensing.py and the ML-169 CI workflow.

## Verification

```powershell
python -m ruff check app/modules/dispensing tests/test_ml169_dispensing.py
python -m unittest tests.test_ml169_dispensing.DispensingContractTests -v
```

For database tests, create a **dedicated disposable PostgreSQL database** using
the same DB_HOST/DB_PORT/DB_USER/DB_PASSWORD settings as your environment, then:

```powershell
$env:DB_NAME = 'medilink_ml169_test'
python -m alembic upgrade head
$env:ML169_TEST_DATABASE_URL = python -c "from app.database.session import DB_URL; print(DB_URL.render_as_string(hide_password=False))"
python -m unittest tests.test_ml169_dispensing -v
```

Keep the URL in the environment; do not print it. The concurrency tests commit
synthetic fixtures to the disposable database so independent connections can
exercise real locks. Other database tests use rollback-isolated transactions.
The CI workflow creates and migrates its own PostgreSQL 17 database and executes
this suite plus ML-156 sharing contract/regression tests. Firebase identity and
quota dependencies are overridden; database rules, audit and transactions are real.

Local verification on 2026-12-02: lint and contract tests passed. PostgreSQL
connection timed out in the execution environment, so real database/concurrency
verification remains pending; adding tests or CI does not establish a passing run.
