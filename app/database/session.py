import logging
import os
from collections.abc import AsyncIterator

from dotenv import load_dotenv
from fastapi import Request
from sqlalchemy import event, text
from sqlalchemy.engine import URL
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session

from app.core.config import settings

load_dotenv()

logger = logging.getLogger(__name__)

DB_HOST = os.getenv("DB_HOST", "localhost")
DB_PORT = int(os.getenv("DB_PORT", "5432"))
DB_NAME = os.getenv("DB_NAME", "medilink")
DB_USER = os.getenv("DB_USER", "postgres")
DB_PASSWORD = os.getenv("DB_PASSWORD", "")
DB_POOL_SIZE = int(os.getenv("DB_POOL_SIZE", "5"))
DB_MAX_OVERFLOW = int(os.getenv("DB_MAX_OVERFLOW", "10"))

DB_URL = URL.create(
    drivername="postgresql+asyncpg",
    username=DB_USER,
    password=DB_PASSWORD,
    host=DB_HOST,
    port=DB_PORT,
    database=DB_NAME,
)


class RequestAuditSyncSession(Session):
    """Synchronous session underlying the request-aware AsyncSession."""


@event.listens_for(RequestAuditSyncSession, "before_commit")
def append_request_audit_before_commit(session: RequestAuditSyncSession) -> None:
    """Join API request evidence to the business transaction before it commits."""
    request = session.info.get("api_request")
    if request is None or session.info.get("api_request_audit_recorded"):
        return

    path = request.url.path
    api_prefix = settings.api_v1_prefix.rstrip("/") + "/"
    if not (
        path.startswith(api_prefix)
        or path.startswith("/fhir/r4/")
        or path in {"/health", "/health/database"}
    ):
        return

    route = request.scope.get("route")
    route_template = getattr(route, "path", None) or "unmatched"
    status_code = getattr(request.state, "api_request_status_code", None)
    if not isinstance(status_code, int):
        status_code = getattr(route, "status_code", None)
    if not isinstance(status_code, int):
        status_code = 200
    outcome = getattr(request.state, "api_request_outcome", "success")

    # Import lazily to avoid the audit models -> database module import cycle.
    from app.modules.audit.models import AuditEvent
    from app.modules.audit.schemas import AuditEventInput

    validated = AuditEventInput(
        actor_user_id=getattr(request.state, "audit_actor_user_id", None),
        actor_client_id=getattr(request.state, "audit_actor_client_id", None),
        action="api.request",
        target_type="api_route",
        outcome=outcome,
        request_id=request.state.request_id,
        metadata={
            "method": request.method,
            "route": route_template,
            "status_code": status_code,
        },
    )
    session.add(
        AuditEvent(
            actor_user_id=validated.actor_user_id,
            actor_client_id=validated.actor_client_id,
            action=validated.action,
            target_type=validated.target_type,
            outcome=validated.outcome,
            request_id=validated.request_id,
            metadata_=validated.metadata,
        )
    )
    session.info["api_request_audit_pending"] = request


@event.listens_for(RequestAuditSyncSession, "after_commit")
def mark_request_audit_persisted(session: RequestAuditSyncSession) -> None:
    request = session.info.pop("api_request_audit_pending", None)
    if request is None:
        return
    session.info["api_request_audit_recorded"] = True
    request.state.api_request_audit_persisted = True


class RequestAuditAsyncSession(AsyncSession):
    """Async request session with transaction-coupled API audit events."""

    sync_session_class = RequestAuditSyncSession


engine = create_async_engine(
    DB_URL,
    pool_size=DB_POOL_SIZE,
    max_overflow=DB_MAX_OVERFLOW,
    pool_pre_ping=True,
    echo=False,
    hide_parameters=True,
)

async_session = async_sessionmaker(
    bind=engine,
    class_=RequestAuditAsyncSession,
    expire_on_commit=False,
    autoflush=False,
)


async def get_session(request: Request) -> AsyncIterator[AsyncSession]:
    async with async_session() as session:
        session.info["api_request"] = request
        yield session


async def init_db() -> None:
    """Verify database connectivity during application startup."""
    await check_database_connection()


async def close_db() -> None:
    await engine.dispose()


async def check_database_connection() -> None:
    async with engine.connect() as connection:
        await connection.execute(text("SELECT 1"))


def is_database_unavailable(error: Exception) -> bool:
    """Recognize connection failures without exposing or reclassifying SQL errors."""
    seen: set[int] = set()
    current = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, DBAPIError):
            if current.connection_invalidated:
                return True
            original = current.orig
            state = getattr(original, "sqlstate", None) or getattr(original, "pgcode", None)
            if isinstance(state, str) and (
                state.startswith("08") or state in {"57P01", "57P02", "57P03"}
            ):
                return True
            if isinstance(original, (ConnectionError, TimeoutError)):
                return True
        if isinstance(current, (ConnectionError, TimeoutError, OSError)):
            trace = current.__traceback__
            while trace is not None:
                module = trace.tb_frame.f_globals.get("__name__", "")
                if module.startswith(("sqlalchemy.", "asyncpg.")):
                    return True
                trace = trace.tb_next
        current = current.__cause__ or current.__context__
    return False
