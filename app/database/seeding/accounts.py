"""Read local mappings from scenario account names to Firebase identities."""

import json
from pathlib import Path

ROLES = frozenset({"patient", "doctor", "pharmacist", "lab_staff", "admin", "super_admin"})


def load_accounts(path: Path) -> dict[str, dict[str, str]]:
    """Validate an account mapping without printing UIDs or contacting Firebase.

    Multiple scenarios may deliberately use the same UID with distinct roles.
    Assignment and authorization must still be verified against the database.
    """
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not data:
        raise ValueError("Account mapping must be a non-empty JSON object")
    result = {}
    for name, entry in data.items():
        if not isinstance(name, str) or not name.strip() or name != name.strip():
            raise ValueError("Account names must be non-empty and have no surrounding whitespace")
        if not isinstance(entry, dict) or set(entry) != {"role", "firebase_uid"}:
            raise ValueError("Each account must contain role and firebase_uid only")
        role, uid = entry["role"], entry["firebase_uid"]
        if not isinstance(role, str) or role not in ROLES:
            raise ValueError("Unsupported account role")
        if not isinstance(uid, str) or not uid.strip() or uid != uid.strip():
            raise ValueError("Firebase UID must be non-empty with no surrounding whitespace")
        result[name] = {"role": role, "firebase_uid": uid}
    return result
