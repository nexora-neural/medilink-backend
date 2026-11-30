"""HTTP endpoints for doctor-owned prescription templates."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.session import get_session
from app.modules.identity.auth import get_current_user
from app.modules.identity.models import User
from app.modules.identity.request_limits import require_authenticated_rate_limit
from app.modules.prescriptions import template_service as service
from app.modules.prescriptions.enums import (
    PrescriptionTemplateStatus,
    PrescriptionTemplateType,
)
from app.modules.prescriptions.schemas import ClinicalWriteErrorResponse, PrescriptionReasonInput
from app.modules.prescriptions.service import confirmation_error
from app.modules.prescriptions.template_schemas import (
    TemplateDetail,
    TemplateInput,
    TemplatePage,
    TemplatePatch,
)


class TemplateRoute(APIRoute):
    """Use the contract's 400 response for malformed JSON on template routes."""

    def get_route_handler(self):
        handler = super().get_route_handler()

        async def handle(request: Request):
            try:
                return await handler(request)
            except RequestValidationError as error:
                if any(item.get("type") == "json_invalid" for item in error.errors()):
                    raise confirmation_error(
                        request,
                        400,
                        "INVALID_REQUEST",
                        "Request body must contain valid JSON.",
                        {"request": ["Invalid JSON body."]},
                    ) from None
                raise

        return handle


router = APIRouter(
    tags=["Prescriptions"],
    route_class=TemplateRoute,
    responses={
        code: {
            "model": ClinicalWriteErrorResponse,
            "description": description,
        }
        for code, description in {
            400: "Invalid action or malformed request",
            401: "Missing/invalid identity",
            403: "Permission denied or inactive verification/account/organization",
            404: "Resource absent or not visible",
            409: "State conflict, stale version, duplicate or idempotency mismatch",
            422: "Field/business validation failed",
            429: "Rate limit exceeded",
            500: "Unexpected failure with safe request_id",
        }.items()
    },
    dependencies=[Depends(require_authenticated_rate_limit)],
)
SessionDep = Annotated[AsyncSession, Depends(get_session)]
UserDep = Annotated[User, Depends(get_current_user)]


def check_query(request: Request, allowed=()):
    if set(request.query_params) - set(allowed):
        raise confirmation_error(
            request,
            422,
            "VALIDATION_ERROR",
            "Unknown query parameter.",
        )


@router.get("/me/prescription-templates", response_model=TemplatePage)
async def list_templates(
    request: Request,
    response: Response,
    session: SessionDep,
    user: UserDep,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
    template_type: PrescriptionTemplateType | None = None,
    status: PrescriptionTemplateStatus | None = None,
) -> TemplatePage:
    check_query(request, {"page", "page_size", "template_type", "status"})

    result = await service.list_templates(
        session=session,
        user=user,
        request=request,
        page=page,
        page_size=page_size,
        template_type=template_type,
        status=status,
    )
    response.headers["Cache-Control"] = "no-store"
    return result


@router.post(
    "/me/prescription-templates",
    response_model=TemplateDetail,
    status_code=201,
)
async def create_template(
    payload: TemplateInput,
    request: Request,
    response: Response,
    session: SessionDep,
    user: UserDep,
) -> TemplateDetail:
    check_query(request)

    result = await service.create_template(
        session=session,
        user=user,
        request=request,
        payload=payload,
    )
    response.headers["Cache-Control"] = "no-store"
    return result


@router.patch(
    "/prescription-templates/{template_id}",
    response_model=TemplateDetail,
)
async def edit_template(
    template_id: UUID,
    payload: TemplatePatch,
    request: Request,
    response: Response,
    session: SessionDep,
    user: UserDep,
) -> TemplateDetail:
    check_query(request)

    result = await service.edit_template(
        session=session,
        user=user,
        request=request,
        template_id=template_id,
        payload=payload,
    )
    response.headers["Cache-Control"] = "no-store"
    return result


@router.post(
    "/prescription-templates/{template_id}/archive",
    response_model=TemplateDetail,
    status_code=201,
)
async def archive_template(
    template_id: UUID,
    payload: PrescriptionReasonInput,
    request: Request,
    response: Response,
    session: SessionDep,
    user: UserDep,
) -> TemplateDetail:
    check_query(request)

    result = await service.archive_template(
        session=session,
        user=user,
        request=request,
        template_id=template_id,
        payload=payload,
    )
    response.headers["Cache-Control"] = "no-store"
    return result
