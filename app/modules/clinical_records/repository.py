"""Clinical typed-table mapping and current authorization evidence."""

from uuid import UUID

from sqlalchemy import Text, and_, cast, func, literal, select, text, union_all
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.clinical_records.models import (
    AllergiesModel,
    ClinicalNotesModel,
    ConditionsModel,
    DiagnosesModel,
    RecordCorrectionsModel,
)
from app.modules.clinical_records.schemas import ClinicalInput, ClinicalListQuery
from app.modules.consent.models import AccessGrant, GrantCategory
from app.modules.consultations.models import Consultation
from app.modules.identity.models import Role, User, UserRole
from app.modules.organizations.models import Organization, OrganizationMembership
from app.modules.profiles.models import ProfessionalProfile

TABLES = {
    "condition": (ConditionsModel, "condition_name", "recorded_at", "description"),
    "diagnosis": (DiagnosesModel, "diagnosis_name", "diagnosed_at", "description"),
    "allergy": (AllergiesModel, "allergen", "recorded_at", "reaction"),
    "note": (ClinicalNotesModel, "note_type", "recorded_at", "note_text"),
}

CORRECTION_TARGETS = {
    "condition": "condition_id",
    "diagnosis": "diagnosis_id",
    "allergy": "allergy_id",
    "note": "clinical_note_id",
}


async def fetch_one(db: AsyncSession, sql: str, **params):
    return (await db.execute(text(sql), params)).mappings().one_or_none()


def records_query():
    """Expose one bounded API shape without a new clinical_records table."""
    queries = []
    for kind, (model, title, timestamp, description) in TABLES.items():
        queries.append(
            select(
                model.id,
                model.patient_user_id,
                model.consultation_id,
                literal(kind).label("type"),
                getattr(model, title).label("title"),
                getattr(model, description).label("description"),
                model.clinical_code,
                cast(model.source, Text).label("source"),
                model.recorded_by,
                model.organization_id,
                cast(model.status, Text).label("status"),
                getattr(model, timestamp).label("recorded_at"),
                model.created_at,
                model.supersedes_id,
                model.correction_reason,
            )
        )
    return union_all(*queries).subquery()


async def find_record(db: AsyncSession, record_id: UUID):
    records = records_query()
    rows = (await db.execute(select(records).where(records.c.id == record_id))).mappings().all()
    # UUIDs are generated independently in the typed tables. Never guess if a
    # corrupt/imported fixture happens to reuse an ID across two record types.
    return rows[0] if len(rows) == 1 else None


async def lock_record(db: AsyncSession, record_id: UUID):
    record = await find_record(db, record_id)
    if record is None:
        return None
    model = TABLES[record["type"]][0]
    return await db.scalar(select(model).where(model.id == record_id).with_for_update())


def record_projection(row, kind: str):
    _, title_field, timestamp_field, description_field = TABLES[kind]
    return {
        "id": row.id,
        "patient_user_id": row.patient_user_id,
        "consultation_id": row.consultation_id,
        "type": kind,
        "title": getattr(row, title_field),
        "description": getattr(row, description_field),
        "clinical_code": row.clinical_code,
        "source": row.source,
        "recorded_by": row.recorded_by,
        "organization_id": row.organization_id,
        "status": row.status,
        "recorded_at": getattr(row, timestamp_field),
        "created_at": row.created_at,
        "supersedes_id": row.supersedes_id,
        "correction_reason": row.correction_reason,
    }


async def history_records(db: AsyncSession, record_id: UUID, page: int, page_size: int):
    record = await find_record(db, record_id)
    if record is None:
        return None
    model = TABLES[record["type"]][0]

    # Walk to the lineage root first, then collect each descendant. Track seen
    # IDs so malformed imported cycles cannot make this traversal loop forever.
    root_id = record_id
    ancestor_ids = {root_id}
    while True:
        row = await db.scalar(select(model).where(model.id == root_id))
        parent_id = row.supersedes_id if row is not None else None
        if parent_id is None or parent_id in ancestor_ids:
            break
        parent = await db.scalar(select(model).where(model.id == parent_id))
        if parent is None:
            break
        root_id = parent_id
        ancestor_ids.add(root_id)

    lineage_ids = [root_id]
    frontier = [root_id]
    seen_descendants = {root_id}
    while frontier:
        children = list(
            (
                await db.scalars(
                    select(model)
                    .where(model.supersedes_id.in_(frontier))
                    .order_by(model.created_at, model.id)
                )
            ).all()
        )
        frontier = [row.id for row in children if row.id not in seen_descendants]
        seen_descendants.update(frontier)
        lineage_ids.extend(frontier)

    total = len(lineage_ids)
    offset = (page - 1) * page_size
    page_ids = lineage_ids[offset : offset + page_size]
    rows_by_id = {
        row.id: row for row in (await db.scalars(select(model).where(model.id.in_(page_ids)))).all()
    }
    rows = [rows_by_id[row_id] for row_id in page_ids if row_id in rows_by_id]
    return {
        "items": [record_projection(row, record["type"]) for row in rows],
        "page": page,
        "page_size": page_size,
        "total": total,
    }


async def create_correction_request(db, record, actor_id: UUID, reason: str):
    kind = record["type"]
    row = RecordCorrectionsModel(
        **{CORRECTION_TARGETS[kind]: record["id"]},
        requested_by=actor_id,
        reason=reason,
        request_status="open",
    )
    db.add(row)
    await db.flush()
    return row


async def lock_correction_request(db, correction_id: UUID):
    return await db.scalar(
        select(RecordCorrectionsModel)
        .where(RecordCorrectionsModel.id == correction_id)
        # A caller may have loaded this row before waiting on another row lock.
        # Refresh from the database after this lock is acquired so its status
        # reflects any decision committed while it was waiting.
        .execution_options(populate_existing=True)
        .with_for_update()
    )


async def find_correction_request(db, correction_id: UUID):
    return await db.scalar(
        select(RecordCorrectionsModel).where(RecordCorrectionsModel.id == correction_id)
    )


async def has_open_correction_request(db, record_id: UUID, kind: str):
    column = getattr(RecordCorrectionsModel, CORRECTION_TARGETS[kind])
    return (
        await db.scalar(
            select(RecordCorrectionsModel.id)
            .where(column == record_id, RecordCorrectionsModel.request_status == "open")
            .limit(1)
        )
        is not None
    )


def correction_target(correction: RecordCorrectionsModel):
    targets = [
        (kind, getattr(correction, column))
        for kind, column in CORRECTION_TARGETS.items()
        if getattr(correction, column) is not None
    ]
    return targets[0] if len(targets) == 1 else None


async def list_correction_requests(db, record_id: UUID, kind: str, page: int, page_size: int):
    column = getattr(RecordCorrectionsModel, CORRECTION_TARGETS[kind])
    filters = [column == record_id]
    total = await db.scalar(
        select(func.count()).select_from(RecordCorrectionsModel).where(*filters)
    )
    rows = (
        await db.scalars(
            select(RecordCorrectionsModel)
            .where(*filters)
            .order_by(RecordCorrectionsModel.created_at.desc(), RecordCorrectionsModel.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    ).all()
    return {"items": rows, "page": page, "page_size": page_size, "total": total or 0}


async def list_records(db: AsyncSession, patient_id: UUID, query: ClinicalListQuery):
    records = records_query()
    filters = [records.c.patient_user_id == patient_id]
    if query.type is not None:
        filters.append(records.c.type == query.type)
    if query.start is not None:
        filters.extend([records.c.recorded_at >= query.start, records.c.recorded_at < query.end])
    total = await db.scalar(select(func.count()).select_from(records).where(*filters))
    result = await db.execute(
        select(records, User.display_name.label("recorded_by_name"))
        .select_from(
            records.outerjoin(
                User,
                and_(records.c.recorded_by == User.id, records.c.source == "doctor"),
            )
        )
        .where(*filters)
        .order_by(records.c.created_at.desc(), records.c.id.desc(), records.c.type)
        .offset((query.page - 1) * query.page_size)
        .limit(query.page_size)
    )
    return {
        "items": result.mappings().all(),
        "page": query.page,
        "page_size": query.page_size,
        "total": total,
    }


async def insert_record(db, patient_id, actor_id, body: ClinicalInput, source, organization_id):
    model, title, timestamp, description = TABLES[body.type]
    values = {
        "patient_user_id": patient_id,
        "recorded_by": actor_id,
        "consultation_id": body.consultation_id,
        "organization_id": organization_id,
        "source": source,
        "status": "active",
        title: body.title,
        timestamp: body.recorded_at,
        description: body.description,
    }
    if body.type == "note":
        values[description] = body.description or ""
    values["clinical_code"] = body.clinical_code
    row = model(**values)
    db.add(row)
    await db.flush()
    return await find_record(db, row.id)


async def current_roles(db, actor_id):
    return set(
        (
            await db.scalars(
                select(Role.code)
                .join(UserRole, UserRole.role_id == Role.id)
                .where(
                    UserRole.user_id == actor_id,
                    UserRole.revoked_at.is_(None),
                )
                .with_for_update(read=True, of=UserRole)
            )
        ).all()
    )


async def verified_doctor(db, actor_id):
    return await db.scalar(
        select(ProfessionalProfile.user_id)
        .where(
            ProfessionalProfile.user_id == actor_id,
            ProfessionalProfile.role == "doctor",
            ProfessionalProfile.verification_status == "approved",
        )
        .with_for_update(read=True)
    )


async def approved_membership(db, actor_id, organization_id):
    return await db.scalar(
        select(OrganizationMembership.id)
        .join(
            Organization,
            Organization.id == OrganizationMembership.organization_id,
        )
        .where(
            OrganizationMembership.user_id == actor_id,
            OrganizationMembership.organization_id == organization_id,
            OrganizationMembership.role == "doctor",
            OrganizationMembership.status == "approved",
            Organization.status == "active",
        )
        .with_for_update(read=True, of=(Organization, OrganizationMembership))
    )


async def grants(db, actor_id, patient_id, consultation_id=None):
    stmt = (
        select(AccessGrant)
        .join(
            GrantCategory,
            GrantCategory.grant_id == AccessGrant.id,
        )
        .where(
            AccessGrant.patient_user_id == patient_id,
            AccessGrant.professional_user_id == actor_id,
            GrantCategory.category == "history_allergies",
            AccessGrant.status == "active",
            AccessGrant.revoked_at.is_(None),
        )
    )
    locks = (AccessGrant, GrantCategory)
    if consultation_id is not None:
        stmt = stmt.join(Consultation, Consultation.grant_id == AccessGrant.id).where(
            Consultation.id == consultation_id,
            Consultation.patient_user_id == patient_id,
            Consultation.doctor_user_id == actor_id,
            Consultation.organization_id.is_not_distinct_from(AccessGrant.organization_id),
            Consultation.ended_at.is_(None),
            AccessGrant.allow_consultation.is_(True),
        )
        locks += (Consultation,)
    result = await db.scalars(stmt.order_by(AccessGrant.id).with_for_update(read=True, of=locks))
    return result.all()


async def consultation_started(db, consultation_id, now):
    return await db.scalar(
        select(Consultation.id).where(
            Consultation.id == consultation_id,
            Consultation.started_at <= now,
        )
    )
