# Password-reset test accounts

These six synthetic Firebase identities are reserved for testing ML-286. They
are separate from the 22 shared test identities, so a password reset does not
interrupt the normal shared QA logins.

| Name | Role | Email alias |
| --- | --- | --- |
| `ml286-reset-patient` | Patient | `nexora.io.dev+ml286-reset-patient@gmail.com` |
| `ml286-reset-doctor` | Doctor | `nexora.io.dev+ml286-reset-doctor@gmail.com` |
| `ml286-reset-pharmacist` | Pharmacist | `nexora.io.dev+ml286-reset-pharmacist@gmail.com` |
| `ml286-reset-lab-staff` | Lab Staff | `nexora.io.dev+ml286-reset-lab-staff@gmail.com` |
| `ml286-reset-admin` | Admin | `nexora.io.dev+ml286-reset-admin@gmail.com` |
| `ml286-reset-super-admin` | Super Admin | `nexora.io.dev+ml286-reset-super-admin@gmail.com` |

The checked-in `app/database/seeding/password_reset_test_accounts.json` maps
these names to fixed Firebase UIDs in `project-medilink-a22e7`. It contains no
passwords, tokens, or service-account credentials. Do not change the six
identities or reuse them for ordinary shared QA scenarios.

## Provisioning (test-project operator only)

Provision only against the dedicated test project. The local `.env` must set
`APP_ENV=local` and `FIREBASE_PROJECT_ID=project-medilink-a22e7`; provide an
explicit `GOOGLE_APPLICATION_CREDENTIALS` service-account file from that same
project. The command validates the project before making Firebase writes and
checks all six email and UID destinations before creating any user.

Choose a new, private output directory that is not inside the repository. The
tool creates it with owner-only permissions and refuses to overwrite existing
manifest or credential files:

```sh
python -m app.database.provision_test_accounts \
  --account-group password-reset \
  --project-id project-medilink-a22e7 \
  --manifest /private/path/ml286-reset-accounts.json \
  --credentials-output /private/path/ml286-reset-passwords.json \
  --apply
```

Keep the password output in an access-restricted location and transfer it into
the team's approved password manager. Never commit it, paste it into chat, or
put it in screenshots, tickets, logs, or source files. If the approved password
manager is not available to the operator, stop before sharing the credentials
and arrange a manual handoff through the team owner. Existing identities are
reused without changing their passwords. If provisioning partially succeeds,
retain the original credential file and use fresh output paths to retry; the
tool will refuse unexpected email or UID collisions rather than adopting them.

The aliases must be confirmed deliverable to the team's approved test inbox
before they are used. Provisioning does not send a reset message or prove inbox
delivery. Do not assume inbox access from the alias alone.

## Seed an isolated local database

Use a dedicated local PostgreSQL database and private upload directory. Apply
the shared mappings and password-reset mappings together so the seed ownership
record remains consistent:

```sh
python -m app.database.seed --profile demo --test-accounts \
  --password-reset-accounts --apply
python -m app.database.seed --profile demo --test-accounts \
  --password-reset-accounts --verify
```

Use the same two flags and manifests for each verification or repeat seed. The
reset accounts have synthetic local role/profile rows. The seed does not bypass
professional verification, account-status checks, or required Admin/Super Admin
MFA. Use a fresh dedicated database and upload directory if an existing seed
ownership record was created without the password-reset manifest.

## Team use and recovery

- Reserve one of the six accounts with the team before testing. One tester at a
  time should use each account because a password reset changes the Firebase
  password for everyone using that identity.
- Use the entry in the approved password manager, then request a reset from the
  MediLink login page. Confirm delivery in the approved test inbox and complete
  the link only in the intended local app environment.
- After the test, save the new password in the approved password manager and
  release the reservation. Do not change credentials on the 22 shared accounts.
- If a reset link expires or is already used, request a fresh one. If a test is
  interrupted after a password change, use the latest password-manager entry;
  if it is unavailable, ask the test-project owner to coordinate recovery. Do
  not reset an account by silently overwriting its Firebase password.
