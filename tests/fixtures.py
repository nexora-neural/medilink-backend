from unittest.mock import AsyncMock


def synthetic_database_check(*, fail: bool = False) -> AsyncMock:
    # Use a synthetic async check; this fixture never connects to a real database.
    if fail:
        return AsyncMock(side_effect=RuntimeError("Synthetic database failure"))
    return AsyncMock(return_value=None)


async def approved_doctor_organization(session, doctor_id):
    """Create a synthetic clinic and approved membership for a clinical grant."""
    from app.modules.organizations.models import Organization, OrganizationMembership

    clinic = Organization(name="Synthetic grant clinic", type="clinic", status="active")
    session.add(clinic)
    await session.flush()
    session.add(OrganizationMembership(
        organization_id=clinic.id, user_id=doctor_id, role="doctor", status="approved",
    ))
    await session.flush()
    return clinic.id
