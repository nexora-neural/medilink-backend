"""Stable identifiers used by local seed profiles."""

from uuid import UUID, uuid5

SEED_NAMESPACE = UUID("aa2822ee-0d90-4b95-a2b9-b7b4e82e9c13")
SEED_VERSION = "3"


def seed_id(profile: str, kind: str, name: str) -> UUID:
    """Return a deterministic UUID within a profile and entity namespace."""
    return uuid5(SEED_NAMESPACE, f"{SEED_VERSION}:{profile}:{kind}:{name}")
