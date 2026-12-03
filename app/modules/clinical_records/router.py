"""ML-68 clinical list, creation and detail operations."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.session import get_session
from app.modules.clinical_records import service
from app.modules.clinical_records.schemas import (
    ClinicalErrorResponse,
    ClinicalHistoryPageQuery,
    ClinicalInput,
    ClinicalListQuery,
    ClinicalRecordRead,
    ClinicalRecordReadPage,
    ClinicalVersionInput,
    CorrectionDecision,
    ReasonInput,
    RecordCorrectionsRead,
    RecordCorrectionsReadPage,
)
from app.modules.identity.auth import AuthenticationError, get_current_user
from app.modules.identity.models import User
from app.modules.identity.request_limits import require_authenticated_rate_limit


class ClinicalRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def handle(request: Request):
            try:
                response = await handler(request)
            except AuthenticationError:
                raise
            except RequestValidationError as exc:
                if not any(error["type"] == "json_invalid" for error in exc.errors()):
                    raise
                status, code, message = 400, "BAD_REQUEST", "Malformed JSON."
            except HTTPException as exc:
                if isinstance(exc, service.ConcealedAccessDenied):
                    request.state.audit_access_denied = True
                codes = {
                    403: "ACCESS_DENIED",
                    404: "RESOURCE_NOT_FOUND",
                    422: "VALIDATION_ERROR",
                }
                if exc.status_code not in codes:
                    code = getattr(exc, "error_code", None)
                    if exc.status_code != 409 or code is None:
                        raise
                    status, message = exc.status_code, exc.detail
                else:
                    status, code, message = exc.status_code, codes[exc.status_code], exc.detail
            else:
                response.headers["Cache-Control"] = "no-store"
                return response
            return JSONResponse(
                status_code=status,
                headers={"Cache-Control": "no-store"},
                content=ClinicalErrorResponse(
                    code=code,
                    message=message,
                    request_id=request.state.request_id,
                ).model_dump(),
            )

        return handle


router = APIRouter(
    tags=["Clinical records"],
    route_class=ClinicalRoute,
    dependencies=[Depends(require_authenticated_rate_limit)],
    responses={
        code: {"model": ClinicalErrorResponse}
        for code in (400, 401, 403, 404, 409, 422, 429, 500, 503)
    },
)
DB = Annotated[AsyncSession, Depends(get_session)]
Actor = Annotated[User, Depends(get_current_user)]


@router.get(
    "/patients/{patient_id}/clinical-records",
    response_model=ClinicalRecordReadPage,
    operation_id="medilink_027",
)
async def list_clinical_records(
    patient_id: UUID,
    query: Annotated[ClinicalListQuery, Query()],
    request: Request,
    db: DB,
    actor: Actor,
):
    """List permitted typed records, retaining original source and status."""
    return await service.list_patient_records(
        db,
        actor,
        patient_id,
        query,
        request.state.request_id,
    )


@router.post(
    "/patients/{patient_id}/clinical-records",
    status_code=201,
    response_model=ClinicalRecordRead,
    operation_id="medilink_028",
)
async def post_clinical_record(
    patient_id: UUID,
    body: ClinicalInput,
    request: Request,
    db: DB,
    actor: Actor,
):
    """Append a patient entry or an authorized doctor's consultation entry."""
    return await service.create_record(db, actor, patient_id, body, request.state.request_id)


@router.get(
    "/clinical-records/{record_id}", response_model=ClinicalRecordRead, operation_id="medilink_037"
)
async def get_clinical_record(record_id: UUID, request: Request, db: DB, actor: Actor):
    """Read one record only after current category authorization."""
    return await service.get_record(db, actor, record_id, request.state.request_id)


@router.post(
    "/clinical-records/{record_id}/versions",
    response_model=ClinicalRecordRead,
    status_code=201,
    operation_id="medilink_029",
)
async def post_clinical_record_version(
    record_id: UUID,
    body: ClinicalVersionInput,
    request: Request,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=8, max_length=128)],
    db: DB,
    actor: Actor,
):
    """Append a corrected version while retaining the original record and source."""
    return await service.create_version(
        db,
        actor,
        record_id,
        body,
        idempotency_key,
        request.state.request_id,
        await request.json(),
    )


@router.get(
    "/clinical-records/{record_id}/history",
    response_model=ClinicalRecordReadPage,
    operation_id="medilink_030",
)
async def get_clinical_record_history(
    record_id: UUID,
    request: Request,
    db: DB,
    actor: Actor,
    query: Annotated[ClinicalHistoryPageQuery, Query()],
):
    """Read the complete linked version lineage for any record in it."""
    return await service.list_history(
        db, actor, record_id, query.page, query.page_size, request.state.request_id
    )


@router.post(
    "/clinical-records/{record_id}/correction-requests",
    response_model=RecordCorrectionsRead,
    status_code=201,
    operation_id="medilink_038",
)
async def post_clinical_correction_request(
    record_id: UUID,
    body: ReasonInput,
    request: Request,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=8, max_length=128)],
    db: DB,
    actor: Actor,
):
    """Let a patient flag an active professional record without changing it."""
    return await service.create_correction_request(
        db,
        actor,
        record_id,
        body,
        idempotency_key,
        request.state.request_id,
        await request.json(),
    )


@router.get(
    "/clinical-records/{record_id}/correction-requests",
    response_model=RecordCorrectionsReadPage,
    operation_id="medilink_039",
)
async def get_clinical_correction_requests(
    record_id: UUID,
    request: Request,
    db: DB,
    actor: Actor,
    query: Annotated[ClinicalHistoryPageQuery, Query()],
):
    """List requests for the patient or the verified original author."""
    return await service.list_correction_requests(
        db, actor, record_id, query.page, query.page_size, request.state.request_id
    )


@router.post(
    "/correction-requests/{correction_id}/decision",
    response_model=RecordCorrectionsRead,
    status_code=201,
    operation_id="medilink_040",
)
async def post_clinical_correction_decision(
    correction_id: UUID,
    body: CorrectionDecision,
    request: Request,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=8, max_length=128)],
    db: DB,
    actor: Actor,
):
    """Record the original doctor's decision without replacing the original row."""
    return await service.decide_correction_request(
        db,
        actor,
        correction_id,
        body,
        idempotency_key,
        request.state.request_id,
        await request.json(),
    )
