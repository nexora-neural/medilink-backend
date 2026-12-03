"""Authorization and business rules for prescription templates."""

from datetime import UTC, datetime

from sqlalchemy.exc import IntegrityError

from app.modules.audit.service import append_event
from app.modules.clinical_records.repository import current_roles, verified_doctor
from app.modules.prescriptions import template_repository as repository
from app.modules.prescriptions.enums import PrescriptionTemplateStatus
from app.modules.prescriptions.service import confirmation_error
from app.modules.prescriptions.template_schemas import (
    TemplateDetail,
    TemplateItemInput,
    TemplatePage,
    TemplateRead,
)


def fail(request, status_code, code, message):
    raise confirmation_error(request, status_code, code, message)


async def require_doctor(session, user, request):
    status = await repository.get_user_status(session, user.id)

    if (
        status != "active"
        or "doctor" not in await current_roles(session, user.id)
        or not await verified_doctor(session, user.id)
    ):
        fail(request, 403, "ACCESS_DENIED", "Permission denied.")


async def require_owned_template(session, user, request, template_id):
    template = await repository.lock_owned_template(session, template_id, user.id)
    if template is None:
        owner_id = await repository.get_template_owner(session, template_id)
        if owner_id is not None and owner_id != user.id:
            request.state.audit_access_denied = True
        fail(request, 404, "RESOURCE_NOT_FOUND", "Template not found.")
    return template


async def validate_items(session, request, items):
    medicine_ids = {item.medicine_id for item in items if item.medicine_id is not None}
    found = await repository.existing_medicine_ids(session, medicine_ids)

    if found != medicine_ids:
        fail(
            request,
            422,
            "VALIDATION_ERROR",
            "One or more medicines do not exist.",
        )


async def build_read(session, template):
    items = await repository.get_items(session, template.id)

    return TemplateRead(
        id=template.id,
        doctor_user_id=template.doctor_user_id,
        name=template.name,
        template_type=template.template_type,
        status=template.status,
        created_at=template.created_at,
        updated_at=template.updated_at,
        items=[
            TemplateItemInput(
                **{
                    field: getattr(item, field)
                    for field in TemplateItemInput.model_fields
                }
            )
            for item in items
        ],
    )


async def record_audit(session, request, user, template, action, metadata):
    await append_event(
        session,
        actor_user_id=user.id,
        action=action,
        target_type="prescription_templates",
        target_id=template.id,
        outcome="success",
        request_id=request.state.request_id,
        metadata=metadata,
    )


def handle_integrity_error(request, error):
    if "uq_prescription_template_active_name" in str(error.orig):
        fail(
            request,
            409,
            "CONFLICT",
            "An active template with this name already exists.",
        )


async def list_templates(
    *,
    session,
    user,
    request,
    page,
    page_size,
    template_type,
    status,
):
    await require_doctor(session, user, request)

    templates, total = await repository.list_owned_templates(
        session,
        doctor_id=user.id,
        page=page,
        page_size=page_size,
        template_type=template_type,
        status=status,
    )

    return TemplatePage(
        items=[await build_read(session, template) for template in templates],
        page=page,
        page_size=page_size,
        total=total,
    )


async def create_template(*, session, user, request, payload):
    try:
        await require_doctor(session, user, request)
        await validate_items(session, request, payload.items)

        template = await repository.create_template(
            session,
            doctor_id=user.id,
            name=payload.name,
            template_type=payload.template_type,
        )
        await repository.add_items(session, template.id, payload.items)

        await record_audit(
            session,
            request,
            user,
            template,
            "prescription_template.created",
            {"item_count": len(payload.items)},
        )

        result = TemplateDetail(template=await build_read(session, template))
        await repository.append_history(
            session,
            template_id=template.id,
            actor_id=user.id,
            action="created",
            before=None,
            after=result.template.model_dump(mode="json"),
            reason=None,
        )
        await session.commit()
        return result

    except IntegrityError as error:
        await session.rollback()
        handle_integrity_error(request, error)
        raise
    except Exception:
        await session.rollback()
        raise


async def edit_template(*, session, user, request, template_id, payload):
    try:
        await require_doctor(session, user, request)
        template = await require_owned_template(session, user, request, template_id)

        if template.status != PrescriptionTemplateStatus.ACTIVE:
            fail(
                request,
                409,
                "INVALID_STATE",
                "Only active templates can be edited.",
            )

        before = (await build_read(session, template)).model_dump(mode="json")

        if payload.items is not None:
            await validate_items(session, request, payload.items)
            await repository.replace_items(session, template.id, payload.items)

        if payload.name is not None:
            template.name = payload.name

        template.updated_at = datetime.now(UTC)
        await session.flush()

        await record_audit(
            session,
            request,
            user,
            template,
            "prescription_template.updated",
            {"changed_fields": sorted(payload.model_fields_set)},
        )

        result = TemplateDetail(template=await build_read(session, template))
        await repository.append_history(
            session,
            template_id=template.id,
            actor_id=user.id,
            action="updated",
            before=before,
            after=result.template.model_dump(mode="json"),
            reason=None,
        )
        await session.commit()
        return result

    except IntegrityError as error:
        await session.rollback()
        handle_integrity_error(request, error)
        raise
    except Exception:
        await session.rollback()
        raise


async def archive_template(*, session, user, request, template_id, payload):
    try:
        await require_doctor(session, user, request)
        template = await require_owned_template(session, user, request, template_id)

        if template.status != PrescriptionTemplateStatus.ACTIVE:
            fail(
                request,
                409,
                "INVALID_STATE",
                "Template is already archived.",
            )

        before = (await build_read(session, template)).model_dump(mode="json")
        template.status = PrescriptionTemplateStatus.ARCHIVED
        template.archived_at = template.updated_at = datetime.now(UTC)
        await session.flush()

        await record_audit(
            session,
            request,
            user,
            template,
            "prescription_template.archived",
            {"previous_status": "active", "status": "archived"},
        )

        result = TemplateDetail(template=await build_read(session, template))
        await repository.append_history(
            session,
            template_id=template.id,
            actor_id=user.id,
            action="archived",
            before=before,
            after=result.template.model_dump(mode="json"),
            reason=payload.reason,
        )
        await session.commit()
        return result

    except Exception:
        await session.rollback()
        raise
