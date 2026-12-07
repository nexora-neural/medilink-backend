"""Safety rules for ownership-based synthetic data cleanup."""

from uuid import UUID

import pytest

from app.database import models as _models  # noqa: F401
from app.database.base import Base
from app.database.seeding.ownership import SeedOwnership, _order_self_referencing_rows


def test_self_referencing_rows_are_deleted_child_before_parent():
    table = Base.metadata.tables["reports"]
    parent = UUID("00000000-0000-4000-8000-000000000001")
    child = UUID("00000000-0000-4000-8000-000000000002")
    grandchild = UUID("00000000-0000-4000-8000-000000000003")
    rows = [
        ({"id": str(parent)}, {"id": parent, "supersedes_id": None}),
        ({"id": str(child)}, {"id": child, "supersedes_id": parent}),
        ({"id": str(grandchild)}, {"id": grandchild, "supersedes_id": child}),
    ]

    ordered = _order_self_referencing_rows(table, rows)

    assert [row[1]["id"] for row in ordered] == [grandchild, child, parent]


def test_self_referencing_cycles_stop_cleanup_safely():
    table = Base.metadata.tables["reports"]
    first = UUID("00000000-0000-4000-8000-000000000011")
    second = UUID("00000000-0000-4000-8000-000000000012")
    rows = [
        ({"id": str(first)}, {"id": first, "supersedes_id": second}),
        ({"id": str(second)}, {"id": second, "supersedes_id": first}),
    ]

    with pytest.raises(RuntimeError, match="cyclic self references"):
        _order_self_referencing_rows(table, rows)


def test_append_only_rows_are_reported_as_reset_blockers(tmp_path):
    tracker = SeedOwnership(tmp_path, "qa", {"database": "seed_qa", "storage_root": str(tmp_path)})
    tracker.state["profiles"]["qa"] = {
        "records": [
            {"table": "verification_decisions"},
            {"table": "audit_events"},
            {"table": "users"},
        ]
    }

    assert tracker.append_only_rows() == {"verification_decisions": 1, "audit_events": 1}
