# Shared Firebase accounts for local UI testing

The shared test project is `project-medilink-a22e7`. Its 22 email/password identities are created once. Developers reuse those Firebase identities against their independent local databases. No password, token, or service-account key is included in this repository.

ML-286 password-reset identities are intentionally managed as a separate six-account group. Follow [password-reset-test-accounts.md](password-reset-test-accounts.md) for their isolated provisioning, seed flags, reservation, and credential handoff. Do not use the shared accounts to test password changes.

## Developer setup

Create a **fresh** dedicated local PostgreSQL database and an empty, absolute private storage path. Set the database variables, `APP_ENV=local`, `PRIVATE_UPLOAD_DIR`, and `FIREBASE_PROJECT_ID=project-medilink-a22e7` in `.env`. Install the locked dependencies and apply the checked-in migrations with `python -m alembic upgrade head`.

Then run:

```sh
python -m app.database.seed --profile qa --test-accounts --apply
python -m app.database.seed --profile qa --test-accounts --verify
```

Use `demo` instead of `qa` for a lighter dataset. `--dry-run` can replace `--apply` to preview without persistent database/storage writes. Reapply uses the same identities and does not duplicate rows. Both apply and verify must use `--test-accounts`; the manifest is part of the profile's immutable configuration. Seed version 3 rejects older manifests. Existing user databases are refused before reassigning an identity; use a fresh dedicated database and storage directory.

The optional value after `--test-accounts` is a custom manifest path. It must match `FIREBASE_PROJECT_ID` and contain exactly the account names and alias emails below, with distinct Firebase UIDs and no credentials. The checked-in default manifest matches the provisioned shared test project.

## Account matrix

All addresses below use `nexora.io.dev+<name>@gmail.com`. Passwords are distributed separately by the test-project owner. Use email/password sign-in, not Google sign-in, for these separate aliases.

| Name | Role | Local state / scenario |
| --- | --- | --- |
| patient-a | Patient | Active, connected clinical journey |
| patient-b | Patient | Active, another connected journey; ownership denial checks |
| patient-empty | Patient | Active, no patient-linked clinical rows |
| patient-suspended | Patient | Suspended account; backend access denied |
| doctor-approved-a | Doctor | Approved; linked patients and grants |
| doctor-approved-b | Doctor | Approved; a different set of linked patients |
| doctor-pending | Doctor | Pending verification |
| doctor-not-submitted | Doctor | Verification not submitted |
| doctor-rejected | Doctor | Rejected verification |
| doctor-more-info | Doctor | More information requested |
| doctor-suspended | Doctor | Suspended account and verification |
| pharmacist-approved-a | Pharmacist | Approved Pharmacy A membership and historical dispensing |
| pharmacist-approved-b | Pharmacist | Approved Pharmacy B membership and separate dispensing |
| pharmacist-pending | Pharmacist | Pending professional verification |
| pharmacist-suspended | Pharmacist | Suspended account and verification |
| lab-approved-a | Lab staff | Approved Laboratory A membership |
| lab-approved-b | Lab staff | Approved Laboratory B membership; reports distributed across A/B |
| lab-pending | Lab staff | Pending professional verification |
| lab-suspended | Lab staff | Suspended account and verification |
| admin-active | Admin | Active local Admin assignment |
| admin-suspended | Admin | Suspended local account |
| superadmin-active | Super Admin | Active local Super Admin assignment |

The alias names do not establish access. The backend uses Firebase UID, local role, account status, verification, organization membership, and current grants. The seeder creates matching local verification applications/history for professional states, except not-submitted. These synthetic applications do not claim genuine credential review and may have no evidence uploads.

The cohort volume remains the documented profile size plus explicit test identities/history. Counts such as 100 patients or 500 prescriptions are dataset totals, not guaranteed per-account totals. Patient A/B each receive their own journey; approved doctors have assigned patients; empty/restricted accounts intentionally have empty or denied views. Seeded dispensing history does not implement a placeholder dispensing endpoint.

## UI checks

Configure the frontend for the same Firebase project and local backend. Run it at **http://localhost:4200**. The backend must use the new seeded database and correct Firebase Admin credentials for token verification.

Check login, role-specific navigation, own records, empty patient state, logout/account switching, professional status screens, and denial of another patient's or organization's data. Firebase authentication can succeed for a locally suspended account, but `/api/v1/me` must return 403 and the UI must reject entry. Pending/rejected professional accounts can authenticate; clinical permissions must still be denied by the relevant guard.

Admin and Super Admin security requirements, including MFA where required, remain enforced. The seed does not enroll a second factor or bypass MFA. Privileged UI actions may require a manual MFA enrollment/challenge. Email aliases are accepted by Firebase; actual inbox delivery must be checked separately. Provisioning does not automatically send verification/reset emails or mark addresses as verified.

## One-time operator provisioning

This command writes to Firebase. Ordinary developers do **not** run it for each local database. Use only the dedicated test project, with operator credentials supplied through `GOOGLE_APPLICATION_CREDENTIALS` and matching `FIREBASE_PROJECT_ID`.

```sh
python -m app.database.provision_test_accounts --project-id project-medilink-a22e7 --manifest /private/path/shared-accounts.json --credentials-output /private/path/shared-passwords.json --apply
```

Use `--account-group password-reset` only for the six dedicated ML-286 reset accounts; the default group remains the existing shared 22 accounts. See the dedicated guide for the full command and safety requirements.

The command checks all email/UID destinations before creating users. Existing expected identities are reused without password resets or status changes; unexpected identity collisions fail. Outputs are created exclusively and never overwritten. The credentials file is written before account creation to retain passwords if a later network request fails. A retry with new output filenames reuses already-created identities; retain the earlier password file for those identities. Neither output should be placed in source control; the password output is required to be outside this repository. Restrict password-file access on Windows using the local filesystem permissions as appropriate. Share login credentials only through the team's approved private channel.
