import json

import pytest

from app.database.seeding.accounts import load_accounts


def test_multiple_scenario_accounts_and_shared_identity(tmp_path):
    mapping = {
        "patient_a": {"role": "patient", "firebase_uid": "uid-a"},
        "patient_b": {"role": "patient", "firebase_uid": "uid-b"},
        "doctor_a": {"role": "doctor", "firebase_uid": "uid-a"},
    }
    path = tmp_path / "accounts.json"
    path.write_text(json.dumps(mapping))
    assert load_accounts(path) == mapping


@pytest.mark.parametrize(
    "mapping",
    [
        {},
        [],
        {"patient_a": {"role": "patient", "firebase_uid": " "}},
        {"patient_a": {"role": "unknown", "firebase_uid": "uid"}},
        {"patient_a": {"role": "patient", "firebase_uid": "uid", "password": "secret"}},
        {" patient_a": {"role": "patient", "firebase_uid": "uid"}},
    ],
)
def test_rejects_invalid_mapping(tmp_path, mapping):
    path = tmp_path / "accounts.json"
    path.write_text(json.dumps(mapping))
    with pytest.raises(ValueError):
        load_accounts(path)
