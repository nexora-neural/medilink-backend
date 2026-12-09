"""Local ownership manifest for safe, exact seed verification and cleanup."""

import hashlib
import heapq
import json
import os
import tempfile
from copy import deepcopy
from datetime import date, datetime, time
from decimal import Decimal
from enum import Enum
from pathlib import Path
from typing import Any
from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncConnection

from app.database import models as _models  # noqa: F401
from app.database.base import Base
from app.database.seeding.identifiers import SEED_VERSION

APPEND_ONLY_TABLES = frozenset(
    {"verification_decisions", "audit_events", "prescription_template_history", "report_identities"}
)


def _json_value(value: Any) -> Any:
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, (UUID, datetime, date, time)):
        return value.isoformat() if isinstance(value, (datetime, date, time)) else str(value)
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, list):
        return [_json_value(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _json_value(item) for key, item in value.items()}
    return value


def _database_value(column, value):
    if value is None:
        return None
    python_type = column.type.python_type
    if python_type is UUID:
        return UUID(value)
    if python_type in {datetime, date, time}:
        return python_type.fromisoformat(value)
    if python_type is Decimal:
        return Decimal(value)
    return python_type(value)


def _order_self_referencing_rows(table, rows):
    """Return owned rows in child-before-parent order for same-table foreign keys."""
    references = [
        foreign_key for foreign_key in table.foreign_keys if foreign_key.column.table is table
    ]
    if not references or len(rows) < 2:
        return rows

    parents_by_value = {}
    for index, (_, row) in enumerate(rows):
        for foreign_key in references:
            target_name = foreign_key.column.name
            parents_by_value[(target_name, row[target_name])] = index

    children_by_parent = {index: set() for index in range(len(rows))}
    incoming = [0] * len(rows)
    for child_index, (_, row) in enumerate(rows):
        for foreign_key in references:
            target = row[foreign_key.parent.name]
            parent_index = parents_by_value.get((foreign_key.column.name, target))
            if parent_index is not None and parent_index != child_index:
                if parent_index not in children_by_parent[child_index]:
                    children_by_parent[child_index].add(parent_index)
                    incoming[parent_index] += 1

    ready = [index for index, count in enumerate(incoming) if count == 0]
    heapq.heapify(ready)
    ordered_indices = []
    while ready:
        child_index = heapq.heappop(ready)
        ordered_indices.append(child_index)
        for parent_index in sorted(children_by_parent[child_index]):
            incoming[parent_index] -= 1
            if incoming[parent_index] == 0:
                heapq.heappush(ready, parent_index)

    if len(ordered_indices) != len(rows):
        raise RuntimeError(f"Seed-owned {table.name} rows have cyclic self references")
    return [rows[index] for index in ordered_indices]


class SeedOwnership:
    """Collect primary-key and row snapshots inserted by the current transaction."""

    def __init__(self, root: Path, profile: str, target: dict[str, str]):
        self.root = root.resolve()
        self.profile = profile
        self.target = target
        self.state_path = self.root / ".medilink-seed-state.json"
        self.records: dict[tuple[str, str], dict[str, Any]] = {}
        self.files: dict[str, dict[str, str]] = {}
        self.created_now = 0
        self.existing_now = 0
        self.state = self._read_state()
        self.original_state = deepcopy(self.state)
        existing = self.state.get("profiles", {}).get(profile)
        self.metadata = deepcopy(existing.get("metadata", {})) if existing else {}
        if existing:
            if existing.get("seed_version") != SEED_VERSION:
                raise RuntimeError(
                    "This profile was created by a different seed version; use a fresh dedicated "
                    "database and private storage directory"
                )
            if existing.get("target") != target:
                raise RuntimeError(
                    "This profile's ownership manifest is bound to a different database "
                    "or storage root"
                )
            for record in existing.get("records", []):
                self.records[(record["table"], json.dumps(record["key"], sort_keys=True))] = record
            self.files = {entry["key"]: entry for entry in existing.get("files", [])}

    def _read_state(self) -> dict[str, Any]:
        if self.state_path.is_symlink():
            raise RuntimeError("Seed ownership manifest must not be a symlink")
        if not self.state_path.exists():
            return {"format_version": 1, "profiles": {}}
        data = json.loads(self.state_path.read_text(encoding="utf-8"))
        if data.get("format_version") != 1 or not isinstance(data.get("profiles"), dict):
            raise RuntimeError("Seed ownership manifest has an unsupported format")
        return data

    async def record_insert(self, connection: AsyncConnection, table_name: str, key: dict):
        table = Base.metadata.tables[table_name]
        normalized_key = {name: _json_value(value) for name, value in key.items()}
        token = (table_name, json.dumps(normalized_key, sort_keys=True))
        if token in self.records:
            self.existing_now += 1
            return
        lookup = {
            name: _database_value(table.c[name], value) for name, value in normalized_key.items()
        }
        row = (await connection.execute(select(table).filter_by(**lookup))).mappings().one_or_none()
        if row is None:
            raise RuntimeError(f"Unable to snapshot newly inserted {table_name} seed row")
        record = {
            "table": table_name,
            "key": normalized_key,
            "snapshot": {name: _json_value(value) for name, value in row.items()},
        }
        self.records[token] = record
        self.created_now += 1

    def record_existing(self):
        self.existing_now += 1

    def record_file(self, key: str, sha256: str):
        existing = self.files.get(key)
        if existing and existing["sha256"] != sha256:
            raise RuntimeError("Seed-owned file checksum changed; refusing to replace ownership")
        self.files[key] = {"key": key, "sha256": sha256}

    def set_metadata(self, metadata: dict[str, Any]):
        self.metadata = metadata

    def write(self):
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.root.is_symlink() or not self.root.is_dir():
            raise RuntimeError("Private seed storage must be a non-symlink directory")
        profiles = self.state.setdefault("profiles", {})
        profiles[self.profile] = {
            "seed_version": SEED_VERSION,
            "target": self.target,
            "metadata": self.metadata,
            "records": sorted(
                self.records.values(),
                key=lambda record: (record["table"], json.dumps(record["key"], sort_keys=True)),
            ),
            "files": sorted(self.files.values(), key=lambda entry: entry["key"]),
        }
        payload = json.dumps(self.state, sort_keys=True, indent=2) + "\n"
        fd, temporary = tempfile.mkstemp(prefix=".medilink-seed-", dir=self.root)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as output:
                output.write(payload)
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary, self.state_path)
            os.chmod(self.state_path, 0o600)
        except BaseException:
            Path(temporary).unlink(missing_ok=True)
            raise

    def profile_data(self) -> dict[str, Any] | None:
        return self.state.get("profiles", {}).get(self.profile)

    def append_only_rows(self) -> dict[str, int]:
        """Count owned rows protected by the application's append-only contract."""
        profile_data = self.profile_data()
        if profile_data is None:
            return {}
        counts: dict[str, int] = {}
        for record in profile_data.get("records", []):
            table_name = record["table"]
            if table_name in APPEND_ONLY_TABLES:
                counts[table_name] = counts.get(table_name, 0) + 1
        return counts

    def inspect_files(self) -> list[dict[str, Any]]:
        results = []
        for entry in self.files.values():
            key = entry["key"]
            if len(key) != 32 or any(char not in "0123456789abcdef" for char in key):
                results.append({"key": key, "status": "invalid-key"})
                continue
            path = self.root / key
            if path.is_symlink() or not path.is_file():
                results.append({"key": entry["key"], "status": "missing"})
                continue
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            results.append(
                {
                    "key": entry["key"],
                    "status": "valid" if digest == entry["sha256"] else "modified",
                }
            )
        return results

    async def verify_rows(self, connection: AsyncConnection) -> list[dict[str, Any]]:
        results = []
        for record in self.records.values():
            table = Base.metadata.tables[record["table"]]
            key = {
                name: _database_value(table.c[name], value) for name, value in record["key"].items()
            }
            row = (
                (await connection.execute(select(table).filter_by(**key))).mappings().one_or_none()
            )
            if row is None:
                status = "missing"
            else:
                current = {name: _json_value(value) for name, value in row.items()}
                status = "valid" if current == record["snapshot"] else "modified"
            results.append({"table": record["table"], "key": record["key"], "status": status})
        return results

    async def delete_owned_rows(self, connection: AsyncConnection) -> int:
        rank = {table.name: index for index, table in enumerate(Base.metadata.sorted_tables)}
        records_by_table: dict[str, list[dict[str, Any]]] = {}
        for record in self.records.values():
            records_by_table.setdefault(record["table"], []).append(record)
        table_names = sorted(records_by_table, key=lambda name: rank.get(name, -1), reverse=True)
        deleted = 0
        for table_name in table_names:
            table = Base.metadata.tables[table_name]
            existing_rows = []
            for record in records_by_table[table_name]:
                key = {
                    name: _database_value(table.c[name], value)
                    for name, value in record["key"].items()
                }
                row = (
                    (await connection.execute(select(table).filter_by(**key)))
                    .mappings()
                    .one_or_none()
                )
                if row is None:
                    continue
                current = {name: _json_value(value) for name, value in row.items()}
                if current != record["snapshot"]:
                    raise RuntimeError(
                        f"Seed-owned {table_name} row was modified; reset stopped safely"
                    )
                existing_rows.append((record, row))

            for record, _ in _order_self_referencing_rows(table, existing_rows):
                key = {
                    name: _database_value(table.c[name], value)
                    for name, value in record["key"].items()
                }
                result = await connection.execute(delete(table).filter_by(**key))
                deleted += result.rowcount or 0
        return deleted

    def clear_profile(self):
        profiles = self.state.get("profiles", {})
        profiles.pop(self.profile, None)
        if profiles:
            self.write_state_only()
        elif self.state_path.exists():
            self.state_path.unlink()

    def write_state_only(self):
        payload = json.dumps(self.state, sort_keys=True, indent=2) + "\n"
        fd, temporary = tempfile.mkstemp(prefix=".medilink-seed-", dir=self.root)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as output:
                output.write(payload)
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary, self.state_path)
            os.chmod(self.state_path, 0o600)
        except BaseException:
            Path(temporary).unlink(missing_ok=True)
            raise

    def restore_previous_state(self):
        self.state = deepcopy(self.original_state)
        if self.state.get("profiles"):
            self.write_state_only()
        elif self.state_path.exists() and not self.state_path.is_symlink():
            self.state_path.unlink()
