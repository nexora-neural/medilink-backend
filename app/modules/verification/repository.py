"""Database access methods for professional verification."""

from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.documents.models import Document
from app.modules.identity.models import Role, UserRole
from app.modules.profiles.models import ProfessionalProfile
from app.modules.verification.models import (
    VerificationApplication,
    VerificationApplicationDocument,
    VerificationDecision,
)


async def get_professional_profile(
    db: AsyncSession, user_id: UUID, *, lock: bool = False
) -> ProfessionalProfile | None:
    statement = select(ProfessionalProfile).where(ProfessionalProfile.user_id == user_id)
    if lock:
        statement = statement.with_for_update()
    return await db.scalar(statement)


async def get_assigned_professional_roles(db: AsyncSession, user_id: UUID) -> set[str]:
    rows = await db.scalars(
        select(Role.code)
        .join(UserRole, UserRole.role_id == Role.id)
        .where(
            UserRole.user_id == user_id,
            UserRole.revoked_at.is_(None),
            Role.code.in_(("doctor", "pharmacist", "lab_staff")),
        )
    )
    return set(rows.all())


async def get_user_applications(db: AsyncSession, user_id: UUID) -> list[VerificationApplication]:
    result = await db.scalars(
        select(VerificationApplication)
        .where(VerificationApplication.user_id == user_id)
        .order_by(VerificationApplication.submitted_at.desc(), VerificationApplication.id.desc())
    )
    return list(result.all())


async def get_user_applications_page(
    db: AsyncSession, user_id: UUID, *, page: int, page_size: int
) -> tuple[list[VerificationApplication], int]:
    total = await db.scalar(
        select(func.count(VerificationApplication.id)).where(
            VerificationApplication.user_id == user_id
        )
    )
    result = await db.scalars(
        select(VerificationApplication)
        .where(VerificationApplication.user_id == user_id)
        .order_by(VerificationApplication.submitted_at.desc(), VerificationApplication.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    return list(result.all()), int(total or 0)


async def get_review_applications_page(
    db: AsyncSession,
    *,
    page: int,
    page_size: int,
    status: str | None,
    role: str | None,
) -> tuple[list[VerificationApplication], int]:
    filters = []
    if status is not None:
        filters.append(VerificationApplication.status == status)
    if role is not None:
        filters.append(VerificationApplication.role == role)
    total = await db.scalar(
        select(func.count(VerificationApplication.id)).where(*filters)
    )
    result = await db.scalars(
        select(VerificationApplication)
        .where(*filters)
        .order_by(VerificationApplication.submitted_at.desc(), VerificationApplication.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    return list(result.all()), int(total or 0)


async def get_application(
    db: AsyncSession, application_id: UUID, *, lock: bool = False
) -> VerificationApplication | None:
    statement = select(VerificationApplication).where(
        VerificationApplication.id == application_id
    )
    if lock:
        statement = statement.with_for_update()
    return await db.scalar(statement)


async def get_application_decisions_page(
    db: AsyncSession, application_id: UUID, *, page: int, page_size: int
) -> tuple[list[VerificationDecision], int]:
    total = await db.scalar(
        select(func.count(VerificationDecision.id)).where(
            VerificationDecision.application_id == application_id
        )
    )
    result = await db.scalars(
        select(VerificationDecision)
        .where(VerificationDecision.application_id == application_id)
        .order_by(VerificationDecision.decided_at.desc(), VerificationDecision.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    return list(result.all()), int(total or 0)


async def get_application_documents(db: AsyncSession, application_id: UUID) -> list[UUID]:
    result = await db.scalars(
        select(VerificationApplicationDocument.document_id)
        .where(VerificationApplicationDocument.application_id == application_id)
        .order_by(
            VerificationApplicationDocument.attached_at,
            VerificationApplicationDocument.document_id,
        )
    )
    return list(result.all())


async def get_application_evidence_documents(
    db: AsyncSession, application_id: UUID
) -> list[Document]:
    """Return evidence documents attached to an application."""
    result = await db.scalars(
        select(Document)
        .join(
            VerificationApplicationDocument,
            VerificationApplicationDocument.document_id == Document.id,
        )
        .where(VerificationApplicationDocument.application_id == application_id)
    )
    return list(result.all())


async def get_owned_evidence(db: AsyncSession, document_id: UUID, user_id: UUID) -> Document | None:
    return await db.scalar(
        select(Document)
        .where(
            Document.id == document_id,
            Document.owner_user_id == user_id,
            Document.uploaded_by == user_id,
            Document.patient_user_id.is_(None),
            Document.document_type == "verification_evidence",
            Document.status == "active",
        )
        .with_for_update()
    )


async def get_evidence_owner_id(db: AsyncSession, document_id: UUID) -> UUID | None:
    return await db.scalar(select(Document.owner_user_id).where(Document.id == document_id))
