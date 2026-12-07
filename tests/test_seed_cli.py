"""Command-line configuration and storage preflight behavior."""

import os

import pytest

from app.database.seed import (
    _ensure_seed_storage,
    _load_local_environment,
    _remove_created_files,
    _validate_existing_assets,
)
from app.database.seeding.assets import DocumentAsset


def test_local_dotenv_is_loaded_before_target_validation(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("APP_ENV", raising=False)
    monkeypatch.delenv("DB_HOST", raising=False)
    monkeypatch.delenv("PYTHON_DOTENV_DISABLED", raising=False)
    (tmp_path / ".env").write_text("APP_ENV=test\nDB_HOST=127.0.0.1\n", encoding="utf-8")

    _load_local_environment()

    assert os.environ["APP_ENV"] == "test"
    assert os.environ["DB_HOST"] == "127.0.0.1"


def test_storage_preflight_rejects_unowned_files(tmp_path):
    root = tmp_path / "uploads"
    root.mkdir()
    (root / "user-upload.pdf").write_bytes(b"not owned by the seed")

    class EmptyOwnership:
        state = {"profiles": {}}

    with pytest.raises(RuntimeError, match="files not owned"):
        _ensure_seed_storage(root, EmptyOwnership())


def test_empty_rollback_cleanup_does_not_initialize_private_storage():
    class NoStorageAccess:
        @staticmethod
        def _root():
            raise AssertionError("Empty cleanup must not initialize storage")

    _remove_created_files(NoStorageAccess(), [])


def test_dry_run_storage_validation_does_not_create_target_directory(tmp_path):
    root = tmp_path / "not-created"
    asset = DocumentAsset("synthetic.png", "image/png", b"synthetic image")

    _validate_existing_assets(root, {"a" * 32: asset})

    assert not root.exists()


def test_dry_run_preserves_matching_existing_file(tmp_path):
    root = tmp_path / "uploads"
    root.mkdir()
    key = "b" * 32
    path = root / key
    asset = DocumentAsset("synthetic.png", "image/png", b"synthetic image")
    path.write_bytes(asset.content)

    _validate_existing_assets(root, {key: asset})

    assert path.read_bytes() == asset.content


def test_dry_run_rejects_different_existing_file_without_modifying_it(tmp_path):
    root = tmp_path / "uploads"
    root.mkdir()
    key = "c" * 32
    path = root / key
    path.write_bytes(b"unrelated bytes")
    asset = DocumentAsset("synthetic.png", "image/png", b"expected bytes")

    with pytest.raises(RuntimeError, match="storage collision"):
        _validate_existing_assets(root, {key: asset})

    assert path.read_bytes() == b"unrelated bytes"
