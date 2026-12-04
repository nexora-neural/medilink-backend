
"""Vaccination access rules, versioning and transactional audit."""

from uuid import UUID

from fastapi import HTTPException

from app.core.idempotency import (
    IdempotencyConflict,
    IdempotencyScope,
    lock_and_replay,
    request_digest,
    save_success,
)
from app.modules.audit.service import append_event

from . import repository
from .schemas import (
    VaccinationInput,
    VaccinationsRead,
    VaccinationsReadPage,
    VaccinationVersionInput,
)


class VaccinationError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code


class ConcealedVaccinationNotFound(HTTPException):
    """A public 404 used when authorization requires hiding a record."""

    def __init__(self):
        super().__init__(404, "Vaccination resource was not found.")


class VaccinationConflict(HTTPException):
    def __init__(self, code: str, detail: str):
        super().__init__(409, detail)
        self.error_code = code


def _value(value):
    return getattr(value, "value", value)


def _missing():
    raise HTTPException(404, "Vaccination resource was not found.")


def _concealed_missing():
    raise ConcealedVaccinationNotFound()


def _scope(actor, record_id, key):
    return IdempotencyScope(
        "user",
        actor["id"],
        "createVaccinationVersion",
        str(record_id),
        key,
    )


def _idempotency_conflict():
    return VaccinationConflict(
        "IDEMPOTENCY_CONFLICT",
        "Idempotency key was used with a different request.",
    )


async def _patient_exists(db, patient_id):
    return await repository.fetch_one(
        db,
        """
        SELECT u.id, u.status
        FROM users u
        JOIN patient_profiles p ON p.user_id = u.id
        WHERE u.id = :patient
        FOR SHARE OF u
        """,
        patient=patient_id,
    )


async def _grant(
    db,
    actor_id,
    patient_id,
    consultation_id=None,
):
    consultation_join = ""
    consultation_filter = ""

    if consultation_id is not None:
        consultation_join = """
            JOIN consultations c ON c.grant_id = g.id
        """
        consultation_filter = """
            AND c.id = :consultation
            AND c.patient_user_id = :patient
            AND c.doctor_user_id = :actor
            AND c.organization_id IS NOT DISTINCT FROM g.organization_id
            AND c.started_at <= statement_timestamp()
            AND c.ended_at IS NULL
            AND g.allow_consultation IS TRUE
        """

    sql = f"""
        SELECT g.organization_id
        FROM access_grants g
        JOIN grant_categories gc ON gc.grant_id = g.id
        {consultation_join}
        WHERE {repository.GRANT_ACCESS}
        {consultation_filter}
        ORDER BY g.id
        LIMIT 1
        FOR SHARE OF g, gc
    """

    params = {
        "patient": patient_id,
        "actor": actor_id,
    }

    if consultation_id is not None:
        params["consultation"] = consultation_id

    return await repository.fetch_one(db, sql, **params)


async def _access(
    db,
    actor,
    patient_id,
    consultation_id=None,
):
    patient = await _patient_exists(db, patient_id)

    if patient is None:
        _missing()

    if patient["status"] != "active":
        raise HTTPException(403, "Patient account is inactive.")

    if actor["id"] == patient_id and actor["is_patient"]:
        return "patient", None

    if not actor["is_doctor"]:
        _concealed_missing()

    if not actor["is_verified_doctor"]:
        raise HTTPException(403, "Doctor verification is required.")

    grant = await _grant(
        db,
        actor["id"],
        patient_id,
        consultation_id,
    )

    if grant is None:
        _concealed_missing()

    return "doctor", grant["organization_id"]


async def list_patient_vaccinations(
    db,
    actor,
    patient_id: UUID,
    filters,
    request_id: str,
):
    await _access(db, actor, patient_id)

    result = await repository.list_active(
        db,
        patient_id,
        filters.start,
        filters.end,
        filters.page,
        filters.page_size,
    )

    response = VaccinationsReadPage.model_validate(result)

    await append_event(
        db,
        actor_user_id=actor["id"],
        action="vaccination.listed",
        target_type="patient_record",
        target_id=patient_id,
        outcome="success",
        request_id=request_id,
        metadata={"result_count": len(response.items)},
    )

    return response


async def create_vaccination(
    db,
    actor,
    patient_id: UUID,
    body: VaccinationInput,
    request_id: str,
):
    source, organization_id = await _access(
        db,
        actor,
        patient_id,
        body.consultation_id,
    )

    if source != "doctor":
        raise HTTPException(
            403,
            "Only a verified doctor may create vaccination records.",
        )

    row = await repository.insert_vaccination(
        db,
        body,
        patient_id,
        actor["id"],
        source,
        organization_id,
    )

    response = VaccinationsRead.model_validate(row)

    await append_event(
        db,
        actor_user_id=actor["id"],
        action="vaccination.created",
        target_type="vaccination",
        target_id=response.id,
        outcome="success",
        request_id=request_id,
        metadata={
            "source": source,
        },
    )

    return response


async def create_version(
    db,
    actor,
    record_id: UUID,
    body: VaccinationVersionInput,
    idempotency_key: str,
    request_id: str,
    request_json: dict,
):
    original_row = await repository.lock_vaccination(db, record_id)

    if original_row is None:
        _missing()

    original = original_row
    original_source = _value(original.source)

    source, organization_id = await _access(
        db,
        actor,
        original.patient_user_id,
        (
            body.consultation_id
            if actor["id"] != original.patient_user_id
            else None
        ),
    )

    # Only the original author may create a new version.
    if (
        actor["id"] != original.recorded_by
        or source != original_source
    ):
        raise HTTPException(
            403,
            "Only the original author may correct this vaccination record.",
        )

    if source == "doctor" and organization_id != original.organization_id:
        _concealed_missing()

    scope = _scope(actor, record_id, idempotency_key)
    digest = request_digest(request_json)

    try:
        previous = await lock_and_replay(
            db,
            scope,
            digest,
            repository.fetch_one,
        )
    except IdempotencyConflict as exc:
        raise _idempotency_conflict() from exc

    if previous is not None:
        return VaccinationsRead.model_validate(previous["response_body"])

    if _value(original.status) != "active":
        raise VaccinationConflict(
            "STALE_VERSION",
            "Reload and correct the current vaccination version.",
        )

    insert_body = body
    if source == "patient":
        insert_body = body.model_copy(
            update={"consultation_id": original.consultation_id}
        )

    replacement = await repository.insert_vaccination(
        db,
        insert_body,
        original.patient_user_id,
        original.recorded_by,
        original_source,
        original.organization_id,
        previous=record_id,
        reason=body.reason,
    )

    await repository.mark_superseded(db, record_id)

    response = VaccinationsRead.model_validate(replacement)

    await append_event(
        db,
        actor_user_id=actor["id"],
        action="vaccination.corrected",
        target_type="vaccination",
        target_id=response.id,
        outcome="success",
        request_id=request_id,
        metadata={
            "source": source,
            "supersedes_id": str(record_id),
        },
    )

    await save_success(
        db,
        scope,
        digest,
        201,
        response.model_dump(mode="json"),
    )

    return response


async def list_history(
    db,
    actor,
    record_id: UUID,
    page: int,
    page_size: int,
    request_id: str,
):
    original = await repository.lock_vaccination(db, record_id)

    if original is None:
        _missing()

    await _access(
        db,
        actor,
        original.patient_user_id,
    )

    result = await repository.vaccination_history(
        db,
        record_id,
        page,
        page_size,
    )

    if result is None:
        _missing()

    response = VaccinationsReadPage.model_validate(
        {
            "items": result["items"],
            "page": result["page"],
            "page_size": result["page_size"],
            "total": result["total"],
        }
    )

    await append_event(
        db,
        actor_user_id=actor["id"],
        action="vaccination.history_viewed",
        target_type="vaccination",
        target_id=record_id,
        outcome="success",
        request_id=request_id,
        metadata={"result_count": len(response.items)},
    )

    return response
