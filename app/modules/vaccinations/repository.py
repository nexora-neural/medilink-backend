
"""Database access methods for vaccination records."""

from sqlalchemy import BigInteger, bindparam, func, select, text, true
from sqlalchemy.ext.asyncio import AsyncSession

from .models import Vaccination as VaccinationsModel

vaccinations = VaccinationsModel.__table__
columns = vaccinations.c

vaccination_columns = (
    columns.id,
    columns.patient_user_id,
    columns.vaccine_name,
    columns.administered_on,
    columns.dose_details,
    columns.next_dose_on,
    columns.recorded_by,
    columns.source,
    columns.organization_id,
    columns.notes,
    columns.created_at,
    columns.supersedes_id,
    columns.correction_reason,
)


GRANT_ACCESS = """
    g.patient_user_id = :patient
    AND g.professional_user_id = :actor
    AND g.status = 'active'
    AND g.revoked_at IS NULL
    AND g.starts_at <= statement_timestamp()
    AND g.expires_at > statement_timestamp()
    AND gc.category = 'measurements_vaccinations'
    AND (
        g.organization_id IS NULL
        OR EXISTS (
            SELECT 1
            FROM organizations o
            JOIN organization_memberships om
              ON om.organization_id = o.id
            WHERE o.id = g.organization_id
              AND o.status = 'active'
              AND om.user_id = :actor
              AND om.role = 'doctor'
              AND om.status = 'approved'
        )
    )
"""


async def fetch_one(db: AsyncSession, sql: str, **params):
    return (await db.execute(text(sql), params)).mappings().one_or_none()


async def list_active(
    db: AsyncSession,
    patient,
    start,
    end,
    page,
    page_size,
):
    eligible_rows = select(*vaccination_columns).where(
        columns.patient_user_id == patient,
        columns.status == "active",
    )

    if start is not None:
        eligible_rows = eligible_rows.where(columns.created_at >= start)

    if end is not None:
        eligible_rows = eligible_rows.where(columns.created_at < end)

    eligible = eligible_rows.cte("eligible")
    totals = (
        select(func.count().label("total"))
        .select_from(eligible)
        .subquery("totals")
    )

    offset = min((page - 1) * page_size, 2**63 - 1)

    page_rows = (
        select(eligible)
        .order_by(eligible.c.administered_on.desc(), eligible.c.id.desc())
        .limit(page_size)
        .offset(bindparam("page_offset", offset, type_=BigInteger))
        .lateral("page_rows")
    )

    statement = (
        select(page_rows, totals.c.total)
        .select_from(totals.outerjoin(page_rows, true()))
        .order_by(
            page_rows.c.administered_on.desc(),
            page_rows.c.id.desc(),
        )
    )

    rows = (await db.execute(statement)).mappings().all()

    return {
        "items": [
            {column.key: row[column.key] for column in vaccination_columns}
            for row in rows
            if row["id"] is not None
        ],
        "page": page,
        "page_size": page_size,
        "total": rows[0]["total"],
    }


async def insert_vaccination(
    db,
    body,
    patient,
    actor,
    source,
    organization_id,
    previous=None,
    reason=None,
):
    statement = (
        vaccinations.insert()
        .values(
            patient_user_id=patient,
            consultation_id=body.consultation_id,
            vaccine_name=body.vaccine_name,
            administered_on=body.administered_on,
            dose_details=body.dose_details,
            next_dose_on=body.next_dose_on,
            recorded_by=actor,
            source=source,
            organization_id=organization_id,
            notes=body.notes,
            supersedes_id=previous,
            correction_reason=reason,
        )
        .returning(*vaccination_columns)
    )

    return (await db.execute(statement)).mappings().one()


async def lock_vaccination(db, record_id):
    statement = (
        select(VaccinationsModel)
        .where(columns.id == record_id)
        .with_for_update()
    )
    return await db.scalar(statement)


async def mark_superseded(db, record_id):
    await db.execute(
        vaccinations.update()
        .where(columns.id == record_id)
        .values(status="superseded")
    )


async def vaccination_history(db, record_id, page, page_size):
    original = await db.scalar(
        select(VaccinationsModel).where(columns.id == record_id)
    )
    if original is None:
        return None

    # Walk backwards to the root of this version lineage.
    root_id = record_id
    seen = {root_id}

    while True:
        current = await db.scalar(
            select(VaccinationsModel).where(columns.id == root_id)
        )
        if current is None or current.supersedes_id is None:
            break

        parent_id = current.supersedes_id
        if parent_id in seen:
            break

        parent = await db.scalar(
            select(VaccinationsModel).where(columns.id == parent_id)
        )
        if parent is None:
            break

        root_id = parent_id
        seen.add(root_id)

    # Walk forwards through the version chain.
    lineage = []
    frontier = [root_id]
    seen = {root_id}

    while frontier:
        children = list(
            (
                await db.scalars(
                    select(VaccinationsModel)
                    .where(columns.supersedes_id.in_(frontier))
                    .order_by(
                        VaccinationsModel.created_at,
                        VaccinationsModel.id,
                    )
                )
            ).all()
        )

        frontier = [
            row.id for row in children
            if row.id not in seen
        ]
        seen.update(frontier)
        lineage.extend(frontier)

    lineage.append(root_id)

    total = len(lineage)
    offset = min((page - 1) * page_size, 2**63 - 1)

    # Sort the complete lineage before applying pagination.
    rows = (
        await db.scalars(
            select(VaccinationsModel)
            .where(columns.id.in_(lineage))
            .order_by(
                VaccinationsModel.created_at.desc(),
                VaccinationsModel.id.desc(),
            )
            .limit(page_size)
            .offset(offset)
        )
    ).all()

    return {
        "items": rows,
        "page": page,
        "page_size": page_size,
        "total": total,
    }
