"""Operations, delegated audit, backup evidence and own-patient activity."""

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Request
from fastapi.exceptions import RequestValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.session import get_session
from app.modules.identity.auth import get_current_user
from app.modules.identity.models import User
from app.modules.identity.request_limits import require_authenticated_rate_limit
from app.modules.operations import service
from app.modules.operations.schemas import (
    AuditEventsReadPage,
    BackupPage,
    JobStatus,
    JobStatusPage,
    OperationalSummary,
    PatientActivityPage,
    ReasonInput,
    ReminderHealth,
)
from app.modules.profiles.route import ProfileRoute
from app.workers import health as reminder_health

router = APIRouter(
    tags=["Operations and activity"],
    route_class=ProfileRoute,
    dependencies=[Depends(require_authenticated_rate_limit)],
)
DB = Annotated[AsyncSession, Depends(get_session)]
Actor = Annotated[User, Depends(get_current_user)]
Page = Annotated[int, Query(ge=1)]
PageSize = Annotated[int, Query(ge=1, le=100)]


def queries(request, allowed):
    unknown = set(request.query_params) - set(allowed)
    if unknown:
        raise RequestValidationError(
            [
                {
                    "type": "extra_forbidden",
                    "loc": ("query", name),
                    "msg": "Unknown query field",
                    "input": None,
                }
                for name in sorted(unknown)
            ]
        )


@router.get("/admin/operations", response_model=OperationalSummary)
async def get_operations(request: Request, db: DB, actor: Actor):
    queries(request, set())
    return await service.summary(db, actor)


@router.get("/admin/operations/reminder-health", response_model=ReminderHealth)
async def get_reminder_health(request: Request, db: DB, actor: Actor):
    queries(request, set())
    await service.require_admin(db, actor)
    return await reminder_health.status(db)


@router.get("/admin/jobs", response_model=JobStatusPage)
async def get_jobs(
    request: Request,
    db: DB,
    actor: Actor,
    page: Page = 1,
    page_size: PageSize = 20,
    status: Literal["pending", "running", "succeeded", "failed", "cancelled"] | None = None,
):
    queries(request, {"page", "page_size", "status"})
    return await service.jobs(db, actor, page, page_size, status)


@router.post("/admin/jobs/{job_id}/retry", response_model=JobStatus, status_code=202)
async def post_retry(
    job_id: UUID,
    payload: ReasonInput,
    request: Request,
    db: DB,
    actor: Actor,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=8, max_length=128)],
):
    queries(request, set())
    return await service.retry(
        db,
        actor,
        job_id,
        payload.reason,
        request.state.request_id,
        idempotency_key=idempotency_key,
    )


@router.get("/admin/audit-events", response_model=AuditEventsReadPage)
async def get_audit(
    request: Request,
    db: DB,
    actor: Actor,
    page: Page = 1,
    page_size: PageSize = 20,
    action: Annotated[str | None, Query(max_length=200)] = None,
    start: Annotated[datetime | None, Query(alias="from")] = None,
    end: Annotated[datetime | None, Query(alias="to")] = None,
    request_id: UUID | None = None,
):
    queries(request, {"page", "page_size", "action", "from", "to", "request_id"})
    return await service.audit(db, actor, page, page_size, action, start, end, request_id)


@router.get("/patients/{patient_id}/activity", response_model=PatientActivityPage)
async def get_activity(
    patient_id: UUID,
    request: Request,
    db: DB,
    actor: Actor,
    page: Page = 1,
    page_size: PageSize = 20,
):
    queries(request, {"page", "page_size"})
    return await service.activity(db, actor, patient_id, page, page_size, request=request)


@router.get("/admin/backups", response_model=BackupPage)
async def get_backups(
    request: Request, db: DB, actor: Actor, page: Page = 1, page_size: PageSize = 20
):
    queries(request, {"page", "page_size"})
    return await service.backups(db, actor, page, page_size)


from pathlib import Path
import json
from fastapi import HTTPException
from pydantic import BaseModel

_POLICY_FILE = Path(__file__).resolve().parent / "security_policy_state.json"


class SecurityPolicyRead(BaseModel):
    review_required: bool = True
    security_alerts: bool = True
    last_reason: str | None = None


class SecurityPolicyUpdate(BaseModel):
    review_required: bool
    security_alerts: bool
    reason: str


def _require_super_admin(actor: User) -> None:
    roles = getattr(actor, "roles", None) or []
    if getattr(actor, "role", None) != "super_admin" and "super_admin" not in roles:
        raise HTTPException(status_code=403, detail="Super Admin access required.")


def _load_policy() -> SecurityPolicyRead:
    if _POLICY_FILE.exists():
        try:
            return SecurityPolicyRead(**json.loads(_POLICY_FILE.read_text(encoding="utf-8")))
        except Exception:
            pass
    return SecurityPolicyRead()


@router.get("/admin/security-policy", response_model=SecurityPolicyRead)
async def get_security_policy(actor: Actor):
    _require_super_admin(actor)
    return _load_policy()


@router.patch("/admin/security-policy", response_model=SecurityPolicyRead)
async def update_security_policy(payload: SecurityPolicyUpdate, actor: Actor):
    _require_super_admin(actor)
    if not payload.reason.strip():
        raise HTTPException(status_code=422, detail="Reason is required.")
    state = SecurityPolicyRead(
        review_required=payload.review_required,
        security_alerts=payload.security_alerts,
        last_reason=payload.reason.strip(),
    )
    _POLICY_FILE.write_text(state.model_dump_json(indent=2), encoding="utf-8")
    return state
