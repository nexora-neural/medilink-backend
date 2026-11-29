# ML-192 local backup and restore integration

The backend already creates an encrypted database-and-private-files archive,
prepares an authenticated restore into a new private staging directory, and
exposes backup evidence through `GET /api/v1/admin/backups`. This integration
check ties those pieces together through the application API and records a
restore check only after the restored file access checks pass.

## Isolated PostgreSQL integration test

Use a migrated, empty source database and a separate, empty restore database.
Both names must start with `ml192_test_`; the test refuses any other database
names, a non-`/private/tmp` PostgreSQL socket, a non-empty source user table, or
a restore target that already has public tables. Provision the databases
yourself and do not point this test at a project or shared database. It leaves
synthetic source rows and restored rows in place; it does not drop databases or
delete test records.

Set the connection variables for the disposable source and the restore target:

```sh
export DB_HOST=/private/tmp
export DB_PORT=5432
export DB_USER=your_local_postgres_user
export DB_PASSWORD=your_local_postgres_password
export DB_NAME=ml192_test_source
export ML192_RESTORE_TEST_DATABASE=ml192_test_restore
export ML192_LIVE_RESTORE_TEST=1
```

Run the focused checks from the backend repository root:

```sh
.venv/bin/python -m pytest -q \
  tests/test_restore_check_service.py \
  tests/test_ml192_backup_restore_integration_postgres.py
```

The opt-in PostgreSQL test creates synthetic patient and operations accounts,
stores a private synthetic report, runs the real encrypted backup worker,
rejects a wrong archive key, authenticates and restores the archive into the
empty target, then requests the restored file through the actual document API.
The owner can download the original bytes; another patient, a guessed document
ID, and a storage key used as a guessed document ID are denied. Only after that
verification does it save a `passed` restore-check result and audit event. It
then reads the backup and restore-check fields through the actual operations
API as an administrator.

The regular offline backup, archive, restore, storage, and operations tests
should also pass:

```sh
.venv/bin/python -m pytest -q \
  tests/test_backup_archive.py \
  tests/test_backup_crypto.py \
  tests/test_backup_restore.py \
  tests/test_backup_runner.py \
  tests/test_backup_snapshot.py \
  tests/test_storage.py \
  tests/test_operations.py \
  tests/test_restore_check_service.py
```

## Recording an independently checked restore

`restore_check_status` remains `not_run` when a backup is merely created or
decrypted. After an operator restores an archive into a separate empty database
and private storage location, validates the restored records and permitted file
access, and confirms unauthorized users and guessed IDs/keys are denied, record
the result against its successful backup run:

Run the restored-record and file-access checks against the **restored database**
and its restored private storage. After those checks pass, run the recorder with
the application configured to use the **original/source database** that owns the
completed backup run. The database snapshot captures that backup row while its
status is still `running`; the recorder correctly rejects that row in the
restored copy because it is not yet a completed backup there.

```sh
python -m app.modules.operations.backup_restore_check \
  --backup-run-id <backup-run-uuid> \
  --result passed
```

For a completed check that fails, use `--result failed`. The command will not
record a check against a failed or incomplete backup. Each result updates the
backup row's restore-check status and timestamp and appends a safe
`backup.restore_check` audit event. The operations API returns those fields to
authorized administrators. This command records evidence; it does not itself
restore or verify the archive.

Keep backup archives, restore staging, PostgreSQL credentials, private files,
and encryption keys protected as described in
[`ml-137-implementation-notes.md`](ml-137-implementation-notes.md).
