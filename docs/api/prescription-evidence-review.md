# ML-153 — doctor review of patient-added evidence

## Endpoint and source boundary

`POST /api/v1/prescriptions/{prescription_id}/reviews` accepts an outcome from
`reviewed`, `approved`, `needs_clarification` or `not_accepted`, with optional
notes up to 2,000 characters. Unknown body fields are rejected. It returns the
created `PrescriptionReviewsRead` event with HTTP 201. A required
`Idempotency-Key` header is 8–128 characters long.

The action applies only to a confirmed, active, patient-source prescription.
It appends a `prescription_reviews` row and updates the prescription's latest
`review_status`, `reviewed_by`, `reviewed_at`, `updated_at` and `version` in the
same transaction. A retry with the same key and normalized request body returns
the original 201 response without adding history/audit rows or incrementing the
prescription version. Reusing a key with a different body returns 409
`IDEMPOTENCY_CONFLICT`. An intentional follow-up review uses a new key and
creates a separate history event; the latest event determines the current
review projection. Past review rows are retained.
The prescription's `source`, `prescriber_user_id`, `consultation_id` and
patient-supplied evidence are not modified. `approved` means only that a doctor
reviewed the patient evidence. It never creates a doctor order or permits
pharmacy access or dispensing.

## Authorization and state

The caller must be an active verified doctor with the current prescriptions
category grant, and the grant must permit consultation. The review also
requires an active consultation started for that doctor and patient under that
grant. Grant, category, consultation, doctor, patient and organization status
are rechecked by the shared locked prescription authorization path before the
write. Patient-source prescriptions intentionally have no consultation ID, so
the service resolves an active consultation from the grant rather than writing
consultation data onto the patient's prescription.

Malformed JSON returns 400. Missing and non-visible prescriptions return the
same 404 response. A visible prescription with missing or stale review
authorization returns 403. An unconfirmed, terminal, inconsistent or
non-patient-source record returns 409 after authorization. Invalid outcome,
notes, extra fields or query parameters return the shared safe 422 response.
Private responses use `Cache-Control: no-store`; all writes are rate-limited.

## History and audit

The append-only review row and latest projection update are protected by the
prescription row lock. The prescription version increments once for each
accepted review so concurrent reviews serialize and stale writers observe the
new version. `prescription.evidence.reviewed` is appended in the same database
transaction. The audit metadata records source, previous/current review status
and version numbers; it does not include review notes or other patient text. An
audit failure rolls the review and projection changes back.

## Idempotency contract

The required header is scoped to the acting user, operation and prescription.
The body digest and serialized 201 response are stored in the shared
`api_idempotency_records` table in the same transaction as the review and audit
write. Current authorization is checked before replay. The table already
exists, so no schema migration is required.

## Verification

The existing `prescription_reviews` migration and model provide the required
append-only event table and latest-status fields; the shared idempotency table
also already exists. No schema migration is required. Contract/schema tests and
migrated-PostgreSQL API tests cover validation, retry replay and key mismatch,
review history, missing/non-visible concealment, ended consultations, current
authorization, audit rollback, source preservation and concurrent reviews.
