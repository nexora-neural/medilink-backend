"""Current patient/doctor permissions, append-only creation and transactional audit."""

from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.idempotency import (
    IdempotencyConflict,
    IdempotencyScope,
    lock_and_replay,
    request_digest,
    save_success,
)
from app.modules.audit.service import append_event
from app.modules.clinical_records import repository
from app.modules.clinical_records.models import ClinicalRecordStatus
from app.modules.clinical_records.schemas import (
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
from app.modules.identity.models import User
from app.modules.notifications.repository import create_notification
from app.modules.profiles.models import PatientProfile


def missing():
    raise HTTPException(404, "Clinical resource was not found.")


class ConcealedAccessDenied(HTTPException):
    """A denied access check whose public response conceals the resource."""

    def __init__(self):
        super().__init__(404, "Clinical resource was not found.")


class ClinicalConflict(HTTPException):
    def __init__(self, code: str, detail: str):
        super().__init__(409, detail)
        self.error_code = code


async def access(db, actor: User, patient_id: UUID, body: ClinicalInput | None = None):
    # Share locks prevent status/role/verification/grant/context revocation from
    # racing a committed clinical write. Recheck expiry after acquiring locks.
    status = await db.scalar(
        select(User.status)
        .where(User.id == actor.id)
        .with_for_update(
            read=True,
        )
    )
    if status != "active":
        raise HTTPException(403, "An active account is required.")
    roles = await repository.current_roles(db, actor.id)
    if actor.id == patient_id and "patient" in roles:
        if await db.get(PatientProfile, patient_id) is None:
            missing()
        if body is not None:
            if body.type not in {"condition", "allergy"}:
                raise HTTPException(403, "Patients may record conditions and allergies only.")
            if body.consultation_id is not None:
                raise HTTPException(422, "Omit consultation_id for a patient entry.")
        return "patient", None
    if "doctor" not in roles:
        raise ConcealedAccessDenied()
    if await repository.verified_doctor(db, actor.id) is None:
        raise HTTPException(403, "Doctor verification is required.")
    if body is not None and body.consultation_id is None:
        await access(db, actor, patient_id)
        raise HTTPException(422, "consultation_id is required for doctor entries.")
    candidates = await repository.grants(
        db,
        actor.id,
        patient_id,
        body.consultation_id if body is not None else None,
    )
    for grant in candidates:
        if (
            grant.organization_id is not None
            and await repository.approved_membership(
                db,
                actor.id,
                grant.organization_id,
            )
            is None
        ):
            continue
        patient_status = await db.scalar(
            select(User.status)
            .join(
                PatientProfile,
                PatientProfile.user_id == User.id,
            )
            .where(User.id == patient_id)
            .with_for_update(read=True, of=User)
        )
        now = await db.scalar(select(func.clock_timestamp()))
        if not (grant.starts_at <= now < grant.expires_at):
            continue
        if body is not None and not await repository.consultation_started(
            db,
            body.consultation_id,
            now,
        ):
            continue
        if patient_status != "active":
            raise HTTPException(403, "Patient account is inactive.")
        return "doctor", grant.organization_id
    # Conceal another patient's record and expired/revoked/foreign contexts.
    raise ConcealedAccessDenied()


async def list_patient_records(db, actor, patient_id, query: ClinicalListQuery, request_id):
    try:
        await access(db, actor, patient_id)
        page = ClinicalRecordReadPage.model_validate(
            await repository.list_records(db, patient_id, query),
        )
        await append_event(
            db,
            actor_user_id=actor.id,
            action="clinical_record.listed",
            target_type="patient_record",
            target_id=patient_id,
            outcome="success",
            request_id=request_id,
            metadata={"result_count": len(page.items)},
        )
        await db.commit()
        return page
    except Exception:
        await db.rollback()
        raise


def _scope(actor: User, operation: str, target_id: UUID, idempotency_key: str):
    return IdempotencyScope("user", actor.id, operation, str(target_id), idempotency_key)


def _idempotency_conflict(exc: IdempotencyConflict):
    return ClinicalConflict(
        "IDEMPOTENCY_CONFLICT",
        "Idempotency key was used with a different request.",
    )


async def create_version(
    db: AsyncSession,
    actor: User,
    record_id: UUID,
    body: ClinicalVersionInput,
    idempotency_key: str,
    request_id: str,
    request_json: dict,
):
    try:
        original_row = await repository.lock_record(db, record_id)
        if original_row is None:
            missing()
        original = await repository.find_record(db, record_id)
        source, organization_id = await access(db, actor, original["patient_user_id"], body)
        if actor.id != original["recorded_by"] or source != original["source"]:
            raise HTTPException(403, "Only the original author may correct this record.")
        if source == "doctor" and organization_id != original["organization_id"]:
            raise ConcealedAccessDenied()
        if body.type != original["type"]:
            raise HTTPException(422, "The corrected record type must match the original.")

        scope = _scope(actor, "createClinicalRecordVersion", record_id, idempotency_key)
        digest = request_digest(request_json)
        try:
            previous = await lock_and_replay(db, scope, digest, repository.fetch_one)
        except IdempotencyConflict as exc:
            raise _idempotency_conflict(exc) from exc
        if previous is not None:
            response = ClinicalRecordRead.model_validate(previous["response_body"])
            await db.commit()
            return response
        if original["status"] != "active":
            raise ClinicalConflict("STALE_VERSION", "Reload and correct the current version.")

        model, title_field, timestamp_field, description_field = repository.TABLES[body.type]
        values = {
            "patient_user_id": original_row.patient_user_id,
            "consultation_id": body.consultation_id if source == "doctor" else None,
            "source": original_row.source,
            "recorded_by": original_row.recorded_by,
            "organization_id": original_row.organization_id,
            "status": ClinicalRecordStatus.ACTIVE,
            "correction_reason": body.reason,
            "supersedes_id": record_id,
            title_field: body.title,
            timestamp_field: body.recorded_at,
            description_field: (
                body.description or "" if body.type == "note" else body.description
            ),
            "clinical_code": body.clinical_code,
        }
        replacement_row = model(**values)
        db.add(replacement_row)
        original_row.status = ClinicalRecordStatus.SUPERSEDED
        await db.flush()
        response = ClinicalRecordRead.model_validate(
            await repository.find_record(db, replacement_row.id)
        )
        await append_event(
            db,
            actor_user_id=actor.id,
            action="clinical_record.corrected",
            target_type="clinical_record",
            target_id=response.id,
            outcome="success",
            request_id=request_id,
            metadata={"type": body.type, "source": source, "supersedes_id": str(record_id)},
        )
        await save_success(db, scope, digest, 201, response.model_dump(mode="json"))
        await db.commit()
        return response
    except Exception:
        await db.rollback()
        raise


async def list_history(db, actor, record_id, page, page_size, request_id):
    try:
        record = await repository.find_record(db, record_id)
        if record is None:
            missing()
        await access(db, actor, record["patient_user_id"])
        result = await repository.history_records(db, record_id, page, page_size)
        if result is None:
            missing()
        response = ClinicalRecordReadPage.model_validate(result)
        await append_event(
            db,
            actor_user_id=actor.id,
            action="clinical_record.history_viewed",
            target_type="clinical_record",
            target_id=record_id,
            outcome="success",
            request_id=request_id,
            metadata={"result_count": len(response.items)},
        )
        await db.commit()
        return response
    except Exception:
        await db.rollback()
        raise


async def create_correction_request(
    db: AsyncSession,
    actor: User,
    record_id: UUID,
    body: ReasonInput,
    idempotency_key: str,
    request_id: str,
    request_json: dict,
):
    try:
        original_row = await repository.lock_record(db, record_id)
        if original_row is None:
            missing()
        original = await repository.find_record(db, record_id)
        source, _ = await access(db, actor, original["patient_user_id"])
        if source != "patient" or actor.id != original["patient_user_id"]:
            raise HTTPException(403, "Only the patient may request a correction.")

        scope = _scope(actor, "createClinicalRecordCorrectionRequest", record_id, idempotency_key)
        digest = request_digest(request_json)
        try:
            previous = await lock_and_replay(db, scope, digest, repository.fetch_one)
        except IdempotencyConflict as exc:
            raise _idempotency_conflict(exc) from exc
        if previous is not None:
            response = RecordCorrectionsRead.model_validate(previous["response_body"])
            await db.commit()
            return response
        if original["source"] != "doctor":
            raise ClinicalConflict(
                "INVALID_STATE", "Only a professional clinical record can be flagged."
            )
        if original["status"] != "active":
            raise ClinicalConflict(
                "INVALID_STATE", "Only an active clinical record can be flagged."
            )
        if await repository.has_open_correction_request(db, record_id, original["type"]):
            raise ClinicalConflict(
                "DUPLICATE_CORRECTION_REQUEST",
                "An open correction request already exists for this record.",
            )

        correction = await repository.create_correction_request(db, original, actor.id, body.reason)
        response = RecordCorrectionsRead.model_validate(correction)
        await append_event(
            db,
            actor_user_id=actor.id,
            action="clinical_record.correction_requested",
            target_type="clinical_correction",
            target_id=correction.id,
            outcome="success",
            request_id=request_id,
            metadata={"type": original["type"]},
        )
        await save_success(db, scope, digest, 201, response.model_dump(mode="json"))
        await db.commit()
        return response
    except Exception:
        await db.rollback()
        raise


async def list_correction_requests(db, actor, record_id, page, page_size, request_id):
    try:
        record = await repository.find_record(db, record_id)
        if record is None:
            missing()
        source, _ = await access(db, actor, record["patient_user_id"])
        is_owner_patient = source == "patient" and actor.id == record["patient_user_id"]
        is_original_doctor = source == "doctor" and actor.id == record["recorded_by"]
        if not (is_owner_patient or is_original_doctor):
            raise HTTPException(
                403,
                "Only the patient or original doctor may read correction requests.",
            )
        page_data = await repository.list_correction_requests(
            db, record_id, record["type"], page, page_size
        )
        response = RecordCorrectionsReadPage.model_validate(page_data)
        await append_event(
            db,
            actor_user_id=actor.id,
            action="clinical_record.correction_requests_listed",
            target_type="clinical_record",
            target_id=record_id,
            outcome="success",
            request_id=request_id,
            metadata={"result_count": len(response.items)},
        )
        await db.commit()
        return response
    except Exception:
        await db.rollback()
        raise


async def decide_correction_request(
    db: AsyncSession,
    actor: User,
    correction_id: UUID,
    body: CorrectionDecision,
    idempotency_key: str,
    request_id: str,
    request_json: dict,
):
    try:
        correction = await repository.find_correction_request(db, correction_id)
        if correction is None:
            missing()
        target = repository.correction_target(correction)
        if target is None:
            missing()
        record_type, record_id = target
        original_row = await repository.lock_record(db, record_id)
        if original_row is None:
            missing()
        original = await repository.find_record(db, record_id)
        correction = await repository.lock_correction_request(db, correction_id)
        if correction is None:
            missing()
        source, _ = await access(db, actor, original["patient_user_id"])
        if (
            source != "doctor"
            or original["source"] != "doctor"
            or actor.id != original["recorded_by"]
        ):
            raise HTTPException(403, "Only the verified original doctor may decide this request.")

        scope = _scope(actor, "decideClinicalRecordCorrection", correction_id, idempotency_key)
        digest = request_digest(request_json)
        try:
            previous = await lock_and_replay(db, scope, digest, repository.fetch_one)
        except IdempotencyConflict as exc:
            raise _idempotency_conflict(exc) from exc
        if previous is not None:
            response = RecordCorrectionsRead.model_validate(previous["response_body"])
            await db.commit()
            return response
        if correction.request_status != "open":
            raise ClinicalConflict(
                "INVALID_STATE", "Only an open correction request can be decided."
            )

        replacement_type = None
        if body.replacement_record_id is not None:
            if body.request_status != "accepted":
                raise HTTPException(
                    422,
                    "A replacement record is only valid for an accepted request.",
                )
            replacement = await repository.find_record(db, body.replacement_record_id)
            if (
                replacement is None
                or replacement["type"] != record_type
                or replacement["patient_user_id"] != original["patient_user_id"]
                or replacement["source"] != original["source"]
                or replacement["recorded_by"] != original["recorded_by"]
                or replacement["supersedes_id"] != record_id
            ):
                raise HTTPException(422, "Replacement must be a linked version of this record.")
            replacement_type = record_type

        correction.request_status = body.request_status
        correction.reviewed_by = actor.id
        correction.reviewed_at = await db.scalar(select(func.clock_timestamp()))
        correction.resolution_reason = body.reason
        correction.replacement_record_type = replacement_type
        correction.replacement_record_id = body.replacement_record_id
        await db.flush()
        response = RecordCorrectionsRead.model_validate(correction)
        await append_event(
            db,
            actor_user_id=actor.id,
            action="clinical_record.correction_decided",
            target_type="clinical_correction",
            target_id=correction.id,
            outcome="success",
            request_id=request_id,
            metadata={"status": body.request_status, "type": record_type},
        )
        await save_success(db, scope, digest, 201, response.model_dump(mode="json"))
        await db.commit()
        return response
    except Exception:
        await db.rollback()
        raise


async def get_record(db, actor, record_id, request_id):
    try:
        record = await repository.find_record(db, record_id)
        if record is None:
            missing()
        await access(db, actor, record["patient_user_id"])
        response = ClinicalRecordRead.model_validate(record)
        await append_event(
            db,
            actor_user_id=actor.id,
            action="clinical_record.viewed",
            target_type="clinical_record",
            target_id=record_id,
            outcome="success",
            request_id=request_id,
            metadata={"type": response.type},
        )
        await db.commit()
        return response
    except Exception:
        await db.rollback()
        raise


async def create_record(
    db: AsyncSession,
    actor: User,
    patient_id: UUID,
    body: ClinicalInput,
    request_id: str,
):
    try:
        source, organization_id = await access(db, actor, patient_id, body)
        response = ClinicalRecordRead.model_validate(
            await repository.insert_record(
                db,
                patient_id,
                actor.id,
                body,
                source,
                organization_id,
            )
        )
        await append_event(
            db,
            actor_user_id=actor.id,
            action="clinical_record.created",
            target_type="clinical_record",
            target_id=response.id,
            outcome="success",
            request_id=request_id,
            metadata={"type": body.type, "source": source},
        )
        if source == "doctor" and actor.id != patient_id:
            await create_notification(
                db,
                user_id=patient_id,
                notification_type="clinical_record_added",
                title="New medical record added",
                body=f"Your doctor added a new {body.type.replace('_', ' ')} record to your medical history.",
                related_type="clinical_record",
                related_id=response.id,
                dedupe_key=f"clinical_record_added:{response.id}",
            )
        await db.commit()
        return response
    except Exception:
        await db.rollback()
        raise
