# Patient-reported medication adherence

`GET /api/v1/patients/{patient_id}/adherence?from=<date-time>&to=<date-time>` requires both timezone-aware bounds, with `from` earlier than `to`. The interval is inclusive of `from` and exclusive of `to`. Only occurrences strictly before the database clock are included. The patient can read their own record; a verified doctor needs a current `medication_logs` grant.

The summary counts each past, non-cancelled occurrence of a non-PRN prescription item once. The latest correction head supplies Taken or Skipped; an occurrence without a response counts as Unreported, including when the worker has not yet updated its status. Snoozing does not change the denominator. Historical occurrences remain eligible when their schedule is later ended or cancelled; cancelled occurrences are excluded.

`eligible = taken + skipped + unreported`; `percentage = taken / eligible * 100`. A zero denominator returns `percentage: null`. Clients can display “No eligible doses” when `eligible` is zero. The contract's `label` always reads `Patient-reported adherence`. This endpoint does not write or alter dose response history; a successful read adds an audit event.
