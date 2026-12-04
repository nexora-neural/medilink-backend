"""Database operations for doctor-owned prescription templates."""

from uuid import UUID

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.identity.models import User
from app.modules.prescriptions.core_models import Medicine
from app.modules.prescriptions.enums import (
    PrescriptionTemplateStatus,
    PrescriptionTemplateType,
)
from app.modules.prescriptions.ocr_template_models import (
    PrescriptionTemplateItemModel,
    PrescriptionTemplateModel,
)
from app.modules.prescriptions.schemas import PrescriptionItemInput


async def get_user_status(session: AsyncSession, user_id: UUID):
    return await session.scalar(
        select(User.status).where(User.id == user_id).with_for_update(read=True)
    )


async def lock_owned_template(
    session: AsyncSession,
    template_id: UUID,
    doctor_id: UUID,
) -> PrescriptionTemplateModel | None:
    return await session.scalar(
        select(PrescriptionTemplateModel)
        .where(
            PrescriptionTemplateModel.id == template_id,
            PrescriptionTemplateModel.doctor_user_id == doctor_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )


async def get_template_owner(session: AsyncSession, template_id: UUID) -> UUID | None:
    return await session.scalar(
        select(PrescriptionTemplateModel.doctor_user_id).where(
            PrescriptionTemplateModel.id == template_id
        )
    )


async def list_owned_templates(
    session: AsyncSession,
    *,
    doctor_id: UUID,
    page: int,
    page_size: int,
    template_type: PrescriptionTemplateType | None,
    status: PrescriptionTemplateStatus | None,
) -> tuple[list[PrescriptionTemplateModel], int]:
    statement = select(PrescriptionTemplateModel).where(
        PrescriptionTemplateModel.doctor_user_id == doctor_id
    )

    if template_type is not None:
        statement = statement.where(PrescriptionTemplateModel.template_type == template_type)

    if status is not None:
        statement = statement.where(PrescriptionTemplateModel.status == status)

    total = await session.scalar(select(func.count()).select_from(statement.subquery()))

    result = await session.scalars(
        statement.order_by(
            PrescriptionTemplateModel.created_at.desc(),
            PrescriptionTemplateModel.id.desc(),
        )
        .offset((page - 1) * page_size)
        .limit(page_size)
        .with_for_update(read=True)
    )
    return list(result.all()), total or 0


async def existing_medicine_ids(
    session: AsyncSession,
    medicine_ids: set[UUID],
) -> set[UUID]:
    if not medicine_ids:
        return set()

    result = await session.scalars(
        select(Medicine.id).where(Medicine.id.in_(medicine_ids)).with_for_update(read=True)
    )
    return set(result.all())


async def create_template(
    session: AsyncSession,
    *,
    doctor_id: UUID,
    name: str,
    template_type: PrescriptionTemplateType,
) -> PrescriptionTemplateModel:
    template = PrescriptionTemplateModel(
        doctor_user_id=doctor_id,
        name=name,
        template_type=template_type,
        status=PrescriptionTemplateStatus.ACTIVE,
    )
    session.add(template)
    await session.flush()
    return template


async def add_items(
    session: AsyncSession,
    template_id: UUID,
    items: list[PrescriptionItemInput],
) -> None:
    session.add_all(
        [
            PrescriptionTemplateItemModel(
                template_id=template_id,
                position=position,
                **item.model_dump(exclude={"suggested_reminder_times"}),
            )
            for position, item in enumerate(items, start=1)
        ]
    )
    await session.flush()


async def replace_items(
    session: AsyncSession,
    template_id: UUID,
    items: list[PrescriptionItemInput],
) -> None:
    await session.execute(
        delete(PrescriptionTemplateItemModel).where(
            PrescriptionTemplateItemModel.template_id == template_id
        )
    )
    await add_items(session, template_id, items)


async def get_items(
    session: AsyncSession,
    template_id: UUID,
) -> list[PrescriptionTemplateItemModel]:
    result = await session.scalars(
        select(PrescriptionTemplateItemModel)
        .where(PrescriptionTemplateItemModel.template_id == template_id)
        .order_by(PrescriptionTemplateItemModel.position)
    )
    return list(result.all())


async def append_history(
    session: AsyncSession,
    *,
    template_id: UUID,
    actor_id: UUID,
    action: str,
    before: dict | None,
    after: dict,
    reason: str | None = None,
) -> None:
    from app.modules.prescriptions.template_history_models import PrescriptionTemplateHistory

    session.add(
        PrescriptionTemplateHistory(
            template_id=template_id,
            actor_user_id=actor_id,
            action=action,
            reason=reason,
            before_snapshot=before,
            after_snapshot=after,
        )
    )
    await session.flush()
