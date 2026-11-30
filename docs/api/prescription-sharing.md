# ML-156 prescription sharing

Seven contract operations are mounted under `/api/v1`: create, own list, claim,
share detail, confirm, revoke, and the minimal pharmacy prescription read.

Only the owning active patient may share an active doctor-issued prescription.
The returned 256-bit random claim token is shown once. Only its SHA-256 digest
is stored. The claim expires exactly 15 minutes after creation. Both the shared
account quota and the account/IP resolution quota protect claim requests.

Claiming requires a current approved pharmacist profile and role, plus an
approved pharmacist membership in an active pharmacy. A prescription lock then
a share lock serializes competing claims and lifecycle transitions. A successful
claim records exactly one pharmacist and pharmacy. Claim/detail responses do
not include medicines, attachments, clinical notes, or a general patient grant.

The owning patient confirms the claimed pharmacist before the original claim
expiry. Confirmation revalidates the pharmacist and pharmacy, records the
confirmation instant, and starts a 24-hour prescription-only read grant.
Repeated confirmation cannot extend it. Reads revalidate the active account,
role, verified profile, pharmacy membership, share expiry and active doctor
prescription. Patients cannot use the pharmacy-only read operation.

Revocation is immediate and retains the row and a private reason. The new
`ml156_share_reason` migration adds `prescription_shares.revocation_reason`.
No public response or generic audit metadata exposes that reason or the token.
A downgrade refuses to erase retained reasons. Status `expired` is calculated
at read/transition time; expiry requires no timer job. Existing lifecycle
operations revoke live shares when cancelling or replacing a prescription.

Writes and business audit events commit in one transaction. The pharmacy read
also audits access. Database failures roll back the request. Responses use
private/no-store caching. Unknown input/query fields and bodies on confirm are
rejected. Shared API middleware supplies safe errors and request IDs.

Pharmacy projection includes identities, the selected prescription's medicine
items and dispensed/remaining quantities. Retained reversal quantities are
subtracted from the dispensing total. It does not grant general prescription,
patient record, document or clinical access. Dispensing writes are ML-169 scope.

## Verification

Use a dedicated, migrated disposable PostgreSQL database:

```powershell
$env:ML156_TEST_DATABASE_URL = python -c "from app.database.session import DB_URL; print(DB_URL.render_as_string(hide_password=False))"
python -m unittest tests.test_ml156_shares -v
```

Do not print the URL: it contains the database password. The concurrency case
commits synthetic fixtures to this test database to use independent connections.
Never point it at a database containing real users or clinical records.
The tests override Firebase identity and quotas; database authorization,
constraints, transactions and business audits are real. Live Firebase and
frontend integration require separate deployment verification.

## PR95 contract corrections

Router-level validation rejects unknown query parameters on all seven operations.
A supplied body on confirm is rejected with the documented 400 response; an
empty request remains valid. Runtime OpenAPI publishes medilink_078 through
medilink_084 and the documented eight error responses. Revoke uses ReasonInput
with a trimmed nonblank reason of at most 1000 characters.

The ML-156 prescription sharing workflow runs the sharing contract, real
PostgreSQL, lifecycle and concurrency suites against three disposable
PostgreSQL 17 databases. It complements PV-07 and Windows backup checks.
