"""Patient share management and pharmacist confirmation routes."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.session import get_session
from app.modules.identity.auth import get_current_user
from app.modules.identity.models import User
from app.modules.identity.request_limits import (
    require_authenticated_rate_limit,
    require_resolution_rate_limit,
)
from app.modules.prescriptions import sharing
from app.modules.prescriptions.router import _LifecycleRoute
from app.modules.prescriptions.schemas import ClinicalWriteErrorResponse
from app.modules.prescriptions.service import confirmation_error
from app.modules.prescriptions.share_schemas import (
    ClaimInput,
    PharmacyPrescription,
    ReasonInput,
    ShareCreated,
    ShareDetail,
    ShareDetailPage,
    ShareInput,
)


async def validate_request(request: Request):
    allowed = (
        {"page", "page_size"}
        if request.url.path.endswith(("/me/prescription-shares", "/me/prescription-share-claims"))
        else set()
    )
    if set(request.query_params) - allowed:
        raise confirmation_error(request, 422, "VALIDATION_ERROR", "Unknown query parameter.")
    if request.method == "POST" and request.url.path.endswith("/confirm") and await request.body():
        raise confirmation_error(request, 400, "INVALID_REQUEST", "This operation accepts no body.")


router = APIRouter(
    route_class=_LifecycleRoute,
    tags=["Prescription sharing"],
    dependencies=[Depends(require_authenticated_rate_limit), Depends(validate_request)],
)
ERROR_RESPONSES = {
    code: {"model": ClinicalWriteErrorResponse, "description": description}
    for code, description in {
        400: "Bad request.",
        401: "Authentication required.",
        403: "Permission denied.",
        404: "Resource not found.",
        409: "Invalid state or conflict.",
        422: "Request validation failed.",
        429: "Rate limit exceeded.",
        500: "Internal server error.",
    }.items()
}
DB = Annotated[AsyncSession, Depends(get_session)]
Actor = Annotated[User, Depends(get_current_user)]


@router.post(
    "/prescription-shares",
    operation_id="medilink_078",
    responses=ERROR_RESPONSES,
    response_model=ShareCreated,
    status_code=201,
)
async def create(payload: ShareInput, request: Request, response: Response, db: DB, actor: Actor):
    response.headers["Cache-Control"] = "private, no-store"
    return await sharing.create(db, actor, request, payload)


@router.post(
    "/prescription-shares/claim",
    operation_id="medilink_080",
    responses=ERROR_RESPONSES,
    response_model=ShareDetail,
    dependencies=[Depends(require_resolution_rate_limit)],
)
async def claim(payload: ClaimInput, request: Request, response: Response, db: DB, actor: Actor):
    response.headers["Cache-Control"] = "private, no-store"
    return await sharing.claim(db, actor, request, payload)


@router.get(
    "/me/prescription-shares",
    operation_id="medilink_079",
    responses=ERROR_RESPONSES,
    response_model=ShareDetailPage,
)
async def listing(
    request: Request,
    response: Response,
    db: DB,
    actor: Actor,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
):
    response.headers["Cache-Control"] = "private, no-store"
    return await sharing.listing(db, actor, request, page, page_size)


@router.get(
    "/me/prescription-share-claims",
    responses=ERROR_RESPONSES,
    response_model=ShareDetailPage,
)
async def claim_listing(
    request: Request,
    response: Response,
    db: DB,
    actor: Actor,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
):
    response.headers["Cache-Control"] = "private, no-store"
    return await sharing.listing(db, actor, request, page, page_size, pharmacist=True)


@router.get(
    "/prescription-shares/{share_id}",
    operation_id="medilink_081",
    responses=ERROR_RESPONSES,
    response_model=ShareDetail,
)
async def read(share_id: UUID, request: Request, response: Response, db: DB, actor: Actor):
    response.headers["Cache-Control"] = "private, no-store"
    return await sharing.operate(db, actor, request, share_id, "read")


@router.post(
    "/prescription-shares/{share_id}/confirm",
    operation_id="medilink_082",
    responses=ERROR_RESPONSES,
    response_model=ShareDetail,
)
async def confirm(share_id: UUID, request: Request, response: Response, db: DB, actor: Actor):
    response.headers["Cache-Control"] = "private, no-store"
    return await sharing.operate(db, actor, request, share_id, "confirm")


@router.post(
    "/prescription-shares/{share_id}/revoke",
    operation_id="medilink_083",
    responses=ERROR_RESPONSES,
    response_model=ShareDetail,
    status_code=201,
)
async def revoke(
    share_id: UUID, payload: ReasonInput, request: Request, response: Response, db: DB, actor: Actor
):
    response.headers["Cache-Control"] = "private, no-store"
    return await sharing.operate(db, actor, request, share_id, "revoke", payload)


@router.get(
    "/prescription-shares/{share_id}/prescription",
    operation_id="medilink_084",
    responses=ERROR_RESPONSES,
    response_model=PharmacyPrescription,
)
async def prescription(share_id: UUID, request: Request, response: Response, db: DB, actor: Actor):
    response.headers["Cache-Control"] = "private, no-store"
    return await sharing.operate(db, actor, request, share_id, "prescription")
