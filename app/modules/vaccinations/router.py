
"""API router for vaccination records."""

import logging
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.rate_limits import RateLimitExceeded, RateLimitUnavailable
from app.database.session import get_session
from app.modules.identity.auth import AuthenticationError, get_verified_identity
from app.modules.identity.request_limits import require_authenticated_rate_limit

from .repository import fetch_one
from .schemas import (
    VaccinationInput,
    VaccinationsRead,
    VaccinationsReadPage,
    VaccinationVersionInput,
)
from .service import (
    ConcealedVaccinationNotFound,
    VaccinationError,
    create_vaccination,
    create_version,
    list_history,
    list_patient_vaccinations,
)

logger = logging.getLogger(__name__)


class Error(BaseModel):
    code: str
    message: str
    field_errors: dict[str, list[str]]
    request_id: str


def _http_error_code(exc: HTTPException) -> str:
    """Map HTTP status codes to stable vaccination API error codes."""

    custom_code = getattr(exc, "error_code", None)
    if custom_code:
        return custom_code

    status_codes = {
        400: "BAD_REQUEST",
        401: "AUTHENTICATION_REQUIRED",
        403: "ACCESS_DENIED",
        404: "RESOURCE_NOT_FOUND",
        409: "CONFLICT",
        422: "VALIDATION_ERROR",
        429: "RATE_LIMITED",
        500: "INTERNAL_ERROR",
    }

    detail = str(exc.detail).lower()

    if exc.status_code == 403 and "verification" in detail:
        return "VERIFICATION_REQUIRED"

    return status_codes.get(exc.status_code, "REQUEST_ERROR")


class VaccinationRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def handle(request: Request):
            request_id = getattr(request.state, "request_id", None) or str(uuid4())
            request.state.request_id = request_id
            request.state.vaccination_request_id = request_id

            headers = {
                "X-Request-ID": request_id,
                "Cache-Control": "no-store",
            }
            fields = {}

            try:
                response = await handler(request)
                response.headers.update(headers)
                return response

            except AuthenticationError:
                raise

            except (RateLimitExceeded, RateLimitUnavailable):
                # Allow the application's registered handlers to return
                # the correct 429 or 503 response.
                raise

            except VaccinationError as exc:
                status, code, message = exc.status, exc.code, str(exc)

            except HTTPException as exc:
                if isinstance(exc, ConcealedVaccinationNotFound):
                    request.state.audit_access_denied = True
                status = exc.status_code
                code = _http_error_code(exc)
                message = str(exc.detail)

            except RequestValidationError as exc:
                malformed = any(
                    error["type"] == "json_invalid"
                    for error in exc.errors()
                )
                status = 400 if malformed else 422
                code = "BAD_REQUEST" if malformed else "VALIDATION_ERROR"
                message = (
                    "Malformed JSON."
                    if malformed
                    else "Check the request fields."
                )

                for error in exc.errors():
                    field = ".".join(str(part) for part in error["loc"])
                    fields.setdefault(field, []).append(error["msg"])

            except Exception:
                # Exception messages may contain clinical or SQL context.
                # Keep only the correlation ID in service logs.
                logger.error(
                    "Vaccination request failed [request_id=%s]",
                    request_id,
                )
                status, code, message = (
                    500,
                    "INTERNAL_ERROR",
                    "Unexpected failure.",
                )

            if status == 401:
                headers["WWW-Authenticate"] = "Bearer"

            return JSONResponse(
                status_code=status,
                headers=headers,
                content=Error(
                    code=code,
                    message=message,
                    field_errors=fields,
                    request_id=request_id,
                ).model_dump(),
            )

        return handle


router = APIRouter(
    tags=["Vaccinations"],
    route_class=VaccinationRoute,
    dependencies=[Depends(require_authenticated_rate_limit)],
    responses={
        code: {"model": Error}
        for code in (400, 401, 403, 404, 409, 422, 429, 500, 503)
    },
)

Database = Annotated[AsyncSession, Depends(get_session)]


async def authenticated_uid(
    identity: Annotated[dict, Depends(get_verified_identity)],
) -> str:
    return identity["uid"]


FirebaseUID = Annotated[str, Depends(authenticated_uid)]


class VaccinationFilters(BaseModel):
    model_config = ConfigDict(extra="forbid")

    page: int = Field(default=1, ge=1)
    page_size: int = Field(default=20, ge=1, le=100)
    start: AwareDatetime | None = Field(default=None, alias="from")
    end: AwareDatetime | None = Field(default=None, alias="to")

    @field_validator("start", "end", mode="before")
    @classmethod
    def validate_timestamp(cls, value):
        if value is None:
            return value

        if not isinstance(value, str) or "T" not in value.upper():
            raise ValueError("Use an RFC3339 timestamp with a timezone.")

        return value

    @model_validator(mode="after")
    def validate_window(self):
        if (self.start is None) != (self.end is None):
            raise ValueError("Provide both from and to.")

        if self.start is not None and self.start >= self.end:
            raise ValueError("from must precede to.")

        return self


async def active_actor(db: AsyncSession, uid: str, request: Request):
    actor = await fetch_one(
        db,
        """
        SELECT
            u.id,
            u.status,
            EXISTS (
                SELECT 1
                FROM user_roles ur
                JOIN roles r ON r.id = ur.role_id
                WHERE ur.user_id = u.id
                  AND r.code = 'patient'
                  AND ur.revoked_at IS NULL
            ) AS is_patient,
            EXISTS (
                SELECT 1
                FROM user_roles ur
                JOIN roles r ON r.id = ur.role_id
                WHERE ur.user_id = u.id
                  AND r.code = 'doctor'
                  AND ur.revoked_at IS NULL
            ) AS is_doctor,
            EXISTS (
                SELECT 1
                FROM user_roles ur
                JOIN roles r ON r.id = ur.role_id
                JOIN professional_profiles p ON p.user_id = ur.user_id
                WHERE ur.user_id = u.id
                  AND r.code = 'doctor'
                  AND ur.revoked_at IS NULL
                  AND p.role = 'doctor'
                  AND p.verification_status = 'approved'
            ) AS is_verified_doctor
        FROM users u
        WHERE u.firebase_uid = :uid
        FOR SHARE OF u
        """,
        uid=uid,
    )

    if actor is not None:
        request.state.audit_actor_user_id = actor["id"]

    if actor is None or actor["status"] != "active":
        raise HTTPException(
            403,
            "An active MediLink account is required.",
        )

    return actor


@router.get(
    "/patients/{patient_id}/vaccinations",
    response_model=VaccinationsReadPage,
    operation_id="medilink_033",
    description=(
        "List active vaccination versions. Supply from and to together as timezone-aware "
        "RFC3339 timestamps. They filter the current version's created_at "
        "(from inclusive, to exclusive), not administered_on. Corrections use the "
        "replacement version's created_at. Results remain ordered by administered_on "
        "DESC, id DESC."
    ),
)
async def get_patient_vaccinations(
    patient_id: UUID,
    filters: Annotated[VaccinationFilters, Query()],
    db: Database,
    uid: FirebaseUID,
    request: Request,
):
    async with db.begin():
        actor = await active_actor(db, uid, request)

        return await list_patient_vaccinations(
            db,
            actor,
            patient_id,
            filters,
            request.state.vaccination_request_id,
        )


@router.post(
    "/patients/{patient_id}/vaccinations",
    response_model=VaccinationsRead,
    status_code=201,
    operation_id="medilink_034",
)
async def post_patient_vaccination(
    patient_id: UUID,
    body: VaccinationInput,
    db: Database,
    uid: FirebaseUID,
    request: Request,
):
    async with db.begin():
        actor = await active_actor(db, uid, request)

        return await create_vaccination(
            db,
            actor,
            patient_id,
            body,
            request.state.vaccination_request_id,
        )


@router.post(
    "/vaccinations/{record_id}/versions",
    response_model=VaccinationsRead,
    status_code=201,
    operation_id="medilink_035",
)
async def post_vaccination_version(
    record_id: UUID,
    body: VaccinationVersionInput,
    idempotency_key: Annotated[
        str,
        Header(alias="Idempotency-Key", min_length=8, max_length=128),
    ],
    db: Database,
    uid: FirebaseUID,
    request: Request,
):
    async with db.begin():
        actor = await active_actor(db, uid, request)

        return await create_version(
            db,
            actor,
            record_id,
            body,
            idempotency_key,
            request.state.vaccination_request_id,
            await request.json(),
        )


@router.get(
    "/vaccinations/{record_id}/history",
    response_model=VaccinationsReadPage,
    operation_id="medilink_036",
)
async def get_vaccination_history(
    record_id: UUID,
    db: Database,
    uid: FirebaseUID,
    request: Request,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
):
    async with db.begin():
        actor = await active_actor(db, uid, request)

        return await list_history(
            db,
            actor,
            record_id,
            page,
            page_size,
            request.state.vaccination_request_id,
        )
