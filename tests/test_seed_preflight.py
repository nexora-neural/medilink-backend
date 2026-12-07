import pytest

from app.database.seeding.preflight import validate_target


@pytest.fixture
def valid(tmp_path):
    return {
        "APP_ENV": "test",
        "DB_HOST": "localhost",
        "DB_PORT": "5432",
        "DB_NAME": "demo",
        "DB_USER": "postgres",
        "PRIVATE_UPLOAD_DIR": str(tmp_path),
    }


def test_accepts_explicit_local_target(valid):
    validate_target(valid)


@pytest.mark.parametrize(
    "key,value",
    [
        ("APP_ENV", "production"),
        ("APP_ENV", ""),
        ("DB_HOST", "example.com"),
        ("DB_HOST", ""),
        ("DB_PORT", "0"),
        ("DB_PORT", "x"),
        ("DB_NAME", ""),
        ("DB_NAME", "medilink"),
        ("DB_USER", ""),
        ("PRIVATE_UPLOAD_DIR", "relative"),
    ],
)
def test_rejects_unsafe_or_ambiguous_target(valid, key, value):
    valid[key] = value
    with pytest.raises(ValueError):
        validate_target(valid)


def test_rejects_symlink_storage(valid, tmp_path):
    link = tmp_path / "link"
    link.symlink_to(tmp_path, target_is_directory=True)
    valid["PRIVATE_UPLOAD_DIR"] = str(link)
    with pytest.raises(ValueError):
        validate_target(valid)
