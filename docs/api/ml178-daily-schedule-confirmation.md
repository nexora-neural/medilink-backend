# ML-178 — daily schedule confirmation integration

The doctor prescription draft may include `suggested_reminder_times` on each
prescription item. Values are unique `HH:MM` or `HH:MM:SS` times in the patient's
schedule timezone. They are clinician-authored reminder suggestions, not dose,
frequency, route, course, or instruction fields. The API accepts them only on
doctor-source prescriptions and only for supported non-PRN fixed daily
frequencies. Their count must match the existing daily frequency policy. An
empty list means no suggestions were supplied.

Suggestions are persisted with the prescription item and returned by prescription
read APIs. Draft version checks, edits, review displays and doctor issuance retain
the values. Patient-created drafts and OCR-derived evidence cannot claim doctor
authorship by including this field. Existing rows receive an empty list through
the additive `ml178_reminder_suggestions` migration.

The patient schedule screen loads the signed-in patient's issued prescriptions and
saved schedules. It pre-fills the form with any returned suggestions, but never
marks the schedule confirmed automatically. The patient may adjust times for a
supported daily fixed-time prescription, explicitly acknowledge that reminder
times do not change prescription directions, and submit the existing
`POST /api/v1/patients/{patient_id}/medication-schedules` contract with
`confirmed: true`. A successful server response is the only success signal. A
reload reads saved state from the API again.

For an eligible prescription without suggestions, the patient can enter reminder
times directly; unsupported, PRN, inactive, unissued, or expired prescriptions
cannot create fixed-time schedules. Replacement uses the existing
`POST /api/v1/medication-schedules/{schedule_id}/replacement` operation with the
current `If-Match` version. Server ownership, active status, schedule windows,
frequency count and overlap checks remain authoritative.

This workflow does not implement dose occurrence, snooze, or Taken/Skipped
controls; those remain in the ML-189 / ML-186 boundary. The schedule API and
worker continue to own occurrence generation and reminder delivery. Dispensing
does not update prescription directions or move saved reminder times.

The additive field is documented in
[`prescription-lifecycle.md`](prescription-lifecycle.md) and
[`daily-medication-schedules.md`](daily-medication-schedules.md), with the
corresponding OpenAPI snapshots under this directory.
