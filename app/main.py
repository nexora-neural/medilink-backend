import logging
from contextlib import asynccontextmanager
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from app.api.router import api_router
from app.core.config import settings
from app.core.rate_limits import (
    RateLimitExceeded,
    RateLimitUnavailable,
    rate_limit_exceeded_handler,
    rate_limit_unavailable_handler,
)
from app.database import models as _models  # noqa: F401 - register ORM metadata
from app.database.session import close_db, init_db, is_database_unavailable
from app.modules.audit.service import RequestAuditUnavailable, record_api_request
from app.modules.documents.errors import (
    DocumentError,
    document_error_handler,
)
from app.modules.fhir.router import router as fhir_router
from app.modules.fhir.service import FhirConcealedAccessDenied, FhirExportError
from app.modules.identity.auth import AuthenticationError

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    try:
        await init_db()
        yield
    finally:
        await close_db()


app = FastAPI(
    title=settings.app_name,
    version="0.1.0",
    description="MediLink API development scaffold.",
    debug=False,
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=False,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
    allow_headers=["Accept", "Authorization", "Content-Type", "Idempotency-Key", "If-Match"],
    expose_headers=["X-Request-ID", "Retry-After", "Content-Disposition"],
    max_age=600,
)


@app.middleware("http")
async def assign_request_id(request: Request, call_next):
    request_id = str(uuid4())
    request.state.request_id = request_id

    try:
        response = await call_next(request)
    except Exception as exc:
        if is_database_unavailable(exc):
            logger.error("Database unavailable (request_id=%s)", request_id)
            request.state.database_unavailable = True
            response = JSONResponse(
                status_code=503,
                content={
                    "code": "SERVICE_UNAVAILABLE",
                    "message": "Database is temporarily unavailable.",
                    "field_errors": {},
                    "request_id": request_id,
                },
            )
        else:
            logger.error("Unhandled API error (request_id=%s)", request_id)
            response = JSONResponse(
                status_code=500,
                content={
                    "code": "INTERNAL_ERROR",
                    "message": "Internal server error.",
                    "field_errors": {},
                    "request_id": request_id,
                },
            )

    # Errors created here bypass the inner CORS middleware.
    origin = request.headers.get("origin")
    if origin in settings.cors_origins:
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Access-Control-Expose-Headers"] = (
            "X-Request-ID, Retry-After, Content-Disposition"
        )
        if "origin" not in {
            value.strip().lower() for value in response.headers.get("Vary", "").split(",")
        }:
            response.headers.add_vary_header("Origin")

    response.headers["X-Request-ID"] = request_id
    if response.status_code >= 400:
        response.headers["Cache-Control"] = "no-store"
    api_prefix = settings.api_v1_prefix.rstrip("/") + "/"
    is_versioned_api_request = request.url.path.startswith(api_prefix)
    is_fhir_export_request = request.url.path.startswith("/fhir/r4/")
    is_health_api_request = request.url.path in {"/health", "/health/database"}
    if is_versioned_api_request or is_fhir_export_request or is_health_api_request:
        if not getattr(request.state, "api_request_audit_persisted", False):
            try:
                await record_api_request(request, response)
            except RequestAuditUnavailable:
                if getattr(request.state, "database_unavailable", False):
                    return response
                cors_headers = {
                    name: value
                    for name, value in response.headers.items()
                    if name.lower().startswith("access-control-") or name.lower() == "vary"
                }
                response = JSONResponse(
                    status_code=503,
                    content={
                        "code": "AUDIT_UNAVAILABLE",
                        "message": "Request audit is temporarily unavailable.",
                        "field_errors": {},
                        "request_id": request_id,
                    },
                    headers={
                        **cors_headers,
                        "X-Request-ID": request_id,
                        "Cache-Control": "no-store",
                    },
                )
    return response


@app.exception_handler(AuthenticationError)
async def authentication_error_handler(request: Request, exc: AuthenticationError):
    return JSONResponse(
        status_code=exc.status_code,
        content=exc.detail,
        headers=exc.headers,
    )


@app.exception_handler(FhirExportError)
async def fhir_export_error_handler(request: Request, exc: FhirExportError) -> JSONResponse:
    if isinstance(exc, FhirConcealedAccessDenied):
        request.state.audit_access_denied = True
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "code": exc.code,
            "message": exc.message,
            "field_errors": {},
            "request_id": request.state.request_id,
        },
        headers={"Cache-Control": "no-store"},
    )


@app.exception_handler(RequestValidationError)
async def validation_error_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    """Return fixed messages using declared body, query and path field names."""
    route = request.scope.get("route")
    if getattr(route, "path", None) == "/prescriptions/{prescription_id}/reviews" and any(
        error.get("type") == "json_invalid" for error in exc.errors()
    ):
        return JSONResponse(
            status_code=400,
            content={
                "code": "INVALID_REQUEST",
                "message": "Request body must contain valid JSON.",
                "field_errors": {"request": ["Invalid JSON body."]},
                "request_id": request.state.request_id,
            },
        )

    body_field = getattr(route, "body_field", None)
    field_info = getattr(body_field, "field_info", None)
    body_model = getattr(field_info, "annotation", None)

    known_fields: set[str] = set()
    if isinstance(body_model, type) and issubclass(body_model, BaseModel):
        for name, field in body_model.model_fields.items():
            known_fields.add(name)
            if isinstance(field.alias, str):
                known_fields.add(field.alias)
            if isinstance(field.validation_alias, str):
                known_fields.add(field.validation_alias)

    dependant = getattr(route, "dependant", None)
    parameters = {
        source: {field.alias for field in getattr(dependant, f"{source}_params", ())}
        for source in ("query", "path")
    }
    field_errors: dict[str, list[str]] = {}
    for error in exc.errors():
        location = error.get("loc", ())
        field_name = "request"
        if (
            len(location) >= 2
            and location[0] == "body"
            and isinstance(location[1], str)
            and location[1] in known_fields
        ):
            field_name = location[1]
        elif len(location) == 2 and location[1] in parameters.get(location[0], ()):
            field_name = f"{location[0]}.{location[1]}"

        field_errors[field_name] = ["Invalid value."]

    return JSONResponse(
        status_code=422,
        content={
            "code": "VALIDATION_ERROR",
            "message": "Invalid request input.",
            "field_errors": field_errors,
            "request_id": request.state.request_id,
        },
    )


app.add_exception_handler(
    RateLimitExceeded,
    rate_limit_exceeded_handler,
)

app.add_exception_handler(
    RateLimitUnavailable,
    rate_limit_unavailable_handler,
)

# Private document error handling
app.add_exception_handler(
    DocumentError,
    document_error_handler,
)

# Register API routes only once
app.include_router(
    api_router,
    prefix=settings.api_v1_prefix,
)
app.include_router(fhir_router)


@app.get("/health", tags=["health"])
async def health_check() -> dict[str, str]:
    """Return API process health without exposing configuration or secrets."""
    return {"status": "ok"}
