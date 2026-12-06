# Prescription PDF export

`GET /api/v1/prescriptions/{prescription_id}/pdf` returns the current authorized
prescription projection as a PDF attachment. The endpoint generates the file for
each request and does not store a second copy or change the prescription,
version, review history, or item records.

## Access rules

- A patient can export a prescription on their own record.
- A verified doctor needs the patient's current, unexpired, non-revoked grant
  for the `prescriptions` category.
- This is a read operation. It does not require an active consultation.
- An inactive account or unverified doctor receives `403`. A missing
  prescription and a prescription the caller cannot see receive the same `404`.
- A malformed prescription UUID or an unknown query parameter receives `422`.
- The request is subject to the authenticated API rate limit (`429`; `503` if the
  shared quota store is unavailable). Standard API request auditing stores the
  route, actor, outcome, and status, not PDF content.

## Example

Use a prescription UUID from a synthetic development record or an authorized
record. The PDF response is binary, so save it to a file:

```sh
curl --fail --show-error \
  --header "Authorization: Bearer ${MEDILINK_TOKEN}" \
  --output prescription.pdf \
  "${MEDILINK_API_URL}/api/v1/prescriptions/11111111-2222-4333-8444-555555555555/pdf"
```

A successful response is `200 application/pdf`, with
`Content-Disposition: attachment; filename="prescription-{prescription_id}.pdf"`
and `Cache-Control: private, no-store`. `Content-Disposition` is exposed to
browser JavaScript through the API's CORS response headers.

The export includes source, prescriber/reviewer identity, review status,
lifecycle status, version, linked review history, and all prescription item
fields. Patient-added evidence is identified as patient-supplied and is not
labelled as a doctor-issued prescription.

## Text rendering

Text wraps using the measured WinAnsi widths of the Helvetica and Helvetica-Bold
PDF fonts, with the available width calculated from the page margins and each
field's indentation. Long unbroken values are split at glyph boundaries so
their text remains inside the printable area. Explicit line breaks and blank
lines are retained.

The PDF uses the standard WinAnsi Helvetica font without a vendored Unicode font
asset. Characters outside WinAnsi are preserved as explicit notation such as
`[U+0D9A]` instead of being silently dropped. The PDF remains valid, but those
scripts are not rendered as native glyphs; a licensed Unicode font asset is
needed to support native rendering for every writing system.
