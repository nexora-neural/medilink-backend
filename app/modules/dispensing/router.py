"""ML-169 dispensing and reversal history contract operations."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.session import get_session
from app.modules.dispensing import service
from app.modules.dispensing.schemas import (
    DispenseDetail,
    DispenseDetailPage,
    DispenseHistoryPage,
    DispenseInput,
    ReasonInput,
)
from app.modules.identity.auth import get_current_user
from app.modules.identity.models import User
from app.modules.identity.request_limits import require_authenticated_rate_limit
from app.modules.prescriptions.router import _LifecycleRoute
from app.modules.prescriptions.service import confirmation_error
from app.modules.prescriptions.share_router import ERROR_RESPONSES


async def validate_query(request: Request):
    allowed = {"page", "page_size"} if request.method == "GET" else set()
    if set(request.query_params) - allowed:
        raise confirmation_error(request, 422, "VALIDATION_ERROR", "Unknown query parameter.")


router = APIRouter(
    tags=["Dispensing"],
    route_class=_LifecycleRoute,
    dependencies=[Depends(require_authenticated_rate_limit), Depends(validate_query)],
)
DB = Annotated[AsyncSession, Depends(get_session)]
Actor = Annotated[User, Depends(get_current_user)]
Key = Annotated[
    str, Header(alias="Idempotency-Key", min_length=8, max_length=128, pattern=r"^\S(?:.*\S)?$")
]


@router.post(
    "/dispensing-events",
    response_model=DispenseDetail,
    status_code=201,
    operation_id="medilink_085",
    responses=ERROR_RESPONSES,
)
async def create(
    payload: DispenseInput,
    request: Request,
    response: Response,
    db: DB,
    actor: Actor,
    idempotency_key: Key,
):
    response.headers["Cache-Control"] = "private, no-store"
    return await service.create(db, actor, request, payload, idempotency_key)


@router.get(
    "/me/dispensing-events",
    response_model=DispenseHistoryPage,
    operation_id="medilink_086",
    responses=ERROR_RESPONSES,
)
async def own_history(
    request: Request,
    response: Response,
    db: DB,
    actor: Actor,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
):
    response.headers["Cache-Control"] = "private, no-store"
    return await service.own_history(db, actor, request, page, page_size)


@router.get(
    "/patients/{patient_id}/dispensing-events",
    response_model=DispenseDetailPage,
    operation_id="medilink_087",
    responses=ERROR_RESPONSES,
)
async def patient_history(
    patient_id: UUID,
    request: Request,
    response: Response,
    db: DB,
    actor: Actor,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
):
    response.headers["Cache-Control"] = "private, no-store"
    return await service.patient_history(db, actor, request, patient_id, page, page_size)


@router.post(
    "/dispensing-events/{event_id}/reversal",
    response_model=DispenseDetail,
    status_code=201,
    operation_id="medilink_088",
    responses=ERROR_RESPONSES,
)
async def reverse(
    event_id: UUID,
    payload: ReasonInput,
    request: Request,
    response: Response,
    db: DB,
    actor: Actor,
    idempotency_key: Key,
):
    response.headers["Cache-Control"] = "private, no-store"
    return await service.reverse(db, actor, request, event_id, payload, idempotency_key)
