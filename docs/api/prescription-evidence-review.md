# ML-153 — doctor review of patient-added evidence

## Endpoint and source boundary

`POST /api/v1/prescriptions/{prescription_id}/reviews` accepts an outcome from
`reviewed`, `approved`, `needs_clarification` or `not_accepted`, with optional
notes up to 2,000 characters. Unknown body fields are rejected. It returns the
created `PrescriptionReviewsRead` event with HTTP 201.

The action applies only to a confirmed, active, patient-source prescription.
It appends a `prescription_reviews` row and updates the prescription's latest
`review_status`, `reviewed_by`, `reviewed_at`, `updated_at` and `version` in the
same transaction. Repeated requests create separate history events; the latest
event determines the current review projection. Past review rows are retained.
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

Malformed JSON returns 400. Missing prescriptions return 404. Missing or stale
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

## Idempotency contract note

The baseline OpenAPI described a possible idempotency mismatch under HTTP 409,
but this operation declares no `Idempotency-Key` parameter and its input schema
contains no key. This implementation keeps the agreed request shape and treats
every accepted POST as a new review event. The operation-specific OpenAPI 409
description now states that it represents prescription state conflicts and
that idempotency mismatch does not apply. Supporting replay would require a
separate reviewed contract change.

## Verification

The existing `prescription_reviews` migration and model already provide the
required append-only event table and latest-status fields; ML-153 adds no schema
migration. Contract/schema tests and migrated-PostgreSQL API tests cover
validation, review history, current authorization and consultation, state
conflicts, audit rollback, source preservation and concurrent reviews. The
actual run record and any environment-based skips belong in the task/PR
verification summary.
