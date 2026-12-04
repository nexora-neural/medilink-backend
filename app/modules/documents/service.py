"""ML-36: private document upload and permission-checked retrieval."""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4, uuid5

from fastapi import HTTPException, UploadFile
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.idempotency import (
    IdempotencyConflict,
    IdempotencyScope,
    lock_and_replay,
    request_digest,
    save_success,
)
from app.modules.audit.service import append_event
from app.modules.consent.models import AccessGrant, GrantCategory
from app.modules.documents import repository, storage
from app.modules.documents.enum import DocumentStatus, RecordSource
from app.modules.documents.errors import DocumentError
from app.modules.documents.models import Document
from app.modules.documents.schemas import DocumentRead
from app.modules.identity.authorization import (
    require_doctor_grant,
    require_verified_membership,
)
from app.modules.identity.models import Role, User, UserRole
from app.modules.laboratory.models import (
    Report,
    ReportIdentity,
    ReportStatus,
    UploadRequestStatus,
)
from app.modules.laboratory.report_notifications import notify_report_accepted
from app.modules.profiles.models import PatientProfile, ProfessionalProfile
from app.modules.verification.models import VerificationApplicationDocument

logger = logging.getLogger(__name__)

ALLOWED_TYPES = {
    "prescription",
    "report",
    "verification_evidence",
}


def _reject(
    status: int = 404,
    code: str = "RESOURCE_NOT_FOUND",
    message: str = "Document not found.",
    *,
    access_denied: bool = False,
) -> None:
    """Raise a contract-compliant document error."""
    raise DocumentError(status, code, message, access_denied=access_denied)


async def _has_role(
    db: AsyncSession,
    user: User,
    *roles: str,
) -> bool:
    return bool(
        await db.scalar(
            select(Role.id)
            .join(UserRole, Role.id == UserRole.role_id)
            .where(
                UserRole.user_id == user.id,
                Role.code.in_(roles),
            )
            .limit(1)
        )
    )


async def _audit(
    db: AsyncSession,
    user: User,
    action: str,
    doc_id: UUID,
    request_id: str,
) -> None:
    await append_event(
        db,
        actor_user_id=user.id,
        action=action,
        target_type="document",
        target_id=doc_id,
        outcome="success",
        request_id=request_id,
    )


async def _require_lab_membership(
    db: AsyncSession,
    user: User,
    lab_id: UUID,
) -> None:
    try:
        await require_verified_membership(
            db,
            user,
            "lab_staff",
            lab_id,
        )

    except HTTPException as exc:
        if exc.status_code == 403:
            _reject(
                403,
                "ACCESS_DENIED",
                "Not permitted to upload this document.",
            )
        raise


async def _lab_allowed(
    db: AsyncSession,
    user: User,
    patient_id: UUID,
    request_id: UUID | None,
    supersedes_id: UUID | None,
) -> None:
    if request_id is not None and supersedes_id is not None:
        _reject(
            422,
            "VALIDATION_ERROR",
            "Use either an upload request or a correction reference.",
        )

    if request_id is not None:
        req = await repository.lab_request(db, request_id)

        if (
            req is None
            or req.patient_user_id != patient_id
            or req.status != "active"
            or req.expires_at <= datetime.now(UTC)
        ):
            _reject(
                403,
                "ACCESS_DENIED",
                "Not permitted to upload this document.",
            )

        await _require_lab_membership(
            db,
            user,
            req.laboratory_id,
        )
        return

    if supersedes_id is None:
        _reject(
            403,
            "ACCESS_DENIED",
            "Lab upload request is required.",
        )

    original_report = await db.scalar(
        select(Report)
        .where(Report.document_id == supersedes_id)
        .with_for_update()
    )

    if (
        original_report is None
        or original_report.patient_user_id != patient_id
        or original_report.laboratory_id is None
        or original_report.status != ReportStatus.ACTIVE
    ):
        _reject(
            403,
            "ACCESS_DENIED",
            "Not permitted to correct this report.",
        )

    await _require_lab_membership(
        db,
        user,
        original_report.laboratory_id,
    )


async def _persist_lab_report(
    db: AsyncSession,
    user: User,
    doc: Document,
    *,
    patient_id: UUID,
    upload_request_id: UUID | None,
    supersedes_id: UUID | None,
    correction_reason: str | None,
) -> None:
    """Persist laboratory report and its lineage in the upload transaction."""

    now = datetime.now(UTC)

    if upload_request_id is not None:
        req = await repository.lab_request(db, upload_request_id)

        if (
            req is None
            or req.patient_user_id != patient_id
            or req.status != UploadRequestStatus.ACTIVE
            or req.expires_at <= now
        ):
            _reject(
                409,
                "INVALID_STATE",
                "Upload request is no longer active.",
            )

        identity = ReportIdentity(
            id=uuid4(),
            patient_user_id=patient_id,
            laboratory_id=req.laboratory_id,
            lab_reference=f"upload-{req.id}",
            initial_upload_request_id=req.id,
        )
        db.add(identity)
        await db.flush()

        report = Report(
            id=uuid4(),
            patient_user_id=patient_id,
            laboratory_id=req.laboratory_id,
            report_identity_id=identity.id,
            upload_request_id=req.id,
            document_id=doc.id,
            report_type="report",
            report_date=None,
            notes=None,
            source=RecordSource.LAB_STAFF.value,
            uploaded_by=user.id,
            status=ReportStatus.ACTIVE,
            supersedes_id=None,
            correction_reason=None,
        )
        db.add(report)

        req.status = UploadRequestStatus.USED
        req.used_at = now
        await db.flush()
        await notify_report_accepted(
            db, patient_id=patient_id, report_id=report.id,
        )
        return

    if supersedes_id is None:
        _reject(
            422,
            "VALIDATION_ERROR",
            "Lab upload request or correction reference is required.",
        )

    reason = (correction_reason or "").strip()
    if not reason:
        _reject(
            422,
            "VALIDATION_ERROR",
            "Correction reason is required.",
        )

    # Lock the previous report while checking and updating its state.
    previous_report = await db.scalar(
        select(Report)
        .where(Report.document_id == supersedes_id)
        .with_for_update()
    )

    if (
        previous_report is None
        or previous_report.patient_user_id != patient_id
        or previous_report.laboratory_id is None
        or previous_report.status != ReportStatus.ACTIVE
    ):
        _reject(
            409,
            "INVALID_STATE",
            "Previous report cannot be corrected.",
        )

    # _lab_allowed() has already verified membership for this laboratory.
    replacement = Report(
        id=uuid4(),
        patient_user_id=previous_report.patient_user_id,
        laboratory_id=previous_report.laboratory_id,
        report_identity_id=previous_report.report_identity_id,
        upload_request_id=None,
        document_id=doc.id,
        report_type=previous_report.report_type,
        report_date=previous_report.report_date,
        notes=previous_report.notes,
        source=RecordSource.LAB_STAFF.value,
        uploaded_by=user.id,
        status=ReportStatus.ACTIVE,
        supersedes_id=previous_report.id,
        correction_reason=reason,
    )

    db.add(replacement)
    previous_report.status = ReportStatus.SUPERSEDED

    await db.flush()
    await notify_report_accepted(
        db,
        patient_id=previous_report.patient_user_id,
        report_id=replacement.id,
    )


async def _correction_upload_fingerprint(
    upload: UploadFile,
    *,
    patient_id: UUID,
    document_type: str,
    media_type: str,
    supersedes_id: UUID | None,
    stage_for_report: bool,
) -> str:
    digest = hashlib.sha256()
    size = 0

    await upload.seek(0)
    try:
        while chunk := await upload.read(64 * 1024):
            size += len(chunk)
            if size > 10_485_760:
                _reject(
                    413,
                    "VALIDATION_ERROR",
                    "File size limit exceeded.",
                )
            digest.update(chunk)
    finally:
        await upload.seek(0)

    payload = {
        "patient_id": str(patient_id),
        "document_type": document_type,
        "media_type": media_type,
        "filename": Path(upload.filename or "document").name[:255],
        "sha256": digest.hexdigest(),
        "supersedes_id": str(supersedes_id) if supersedes_id else None,
        "stage_for_report": stage_for_report,
    }
    encoded = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


async def upload_document(
    db: AsyncSession,
    user: User,
    upload: UploadFile,
    media_type: str,
    document_type: str,
    request_id: str,
    *,
    patient_id: UUID | None = None,
    upload_request_id: UUID | None = None,
    verification_application_id: UUID | None = None,
    supersedes_id: UUID | None = None,
    correction_reason: str | None = None,
    stage_for_report: bool = False,
    idempotency_key: str | UUID | None = None,
) -> Document | dict:

    if stage_for_report and (
        patient_id is None
        or patient_id == user.id
        or document_type != "report"
        or (upload_request_id is None) == (supersedes_id is None)
        or correction_reason is not None
    ):
        _reject(
            422, "VALIDATION_ERROR",
            "Stage an initial laboratory report or an authorized correction.",
        )

    if document_type not in ALLOWED_TYPES:
        _reject(
            422,
            "VALIDATION_ERROR",
            "Invalid document type.",
        )

    if correction_reason is not None:
        if (
            document_type != "report"
            or patient_id is None
            or supersedes_id is None
            or upload_request_id is not None
        ):
            _reject(
                422,
                "VALIDATION_ERROR",
                "Invalid correction context.",
            )

    if user.status not in {"active", "pending"}:
        _reject(
            403,
            "ACCESS_DENIED",
            "Account is not eligible.",
        )

    if patient_id is None:
        if (
            document_type != "verification_evidence"
            or upload_request_id is not None
        ):
            _reject(
                422,
                "VALIDATION_ERROR",
                "Invalid verification document context.",
            )

        profile = await db.scalar(
            select(ProfessionalProfile).where(
                ProfessionalProfile.user_id == user.id
            )
        )

        if (
            profile is None
            or profile.role not in {
                "doctor",
                "pharmacist",
                "lab_staff",
            }
        ):
            _reject(
                403,
                "ACCESS_DENIED",
                "Professional profile required.",
            )

        source = RecordSource(profile.role)

    else:
        if (
            document_type == "verification_evidence"
            or verification_application_id is not None
        ):
            _reject(
                422,
                "VALIDATION_ERROR",
                "Invalid patient document context.",
            )

        patient_exists = await db.scalar(
            select(PatientProfile.user_id).where(
                PatientProfile.user_id == patient_id
            )
        )

        if not patient_exists:
            _reject()

        if user.id == patient_id:
            if (
                user.status != "active"
                or not await _has_role(db, user, "patient")
            ):
                _reject(
                    403,
                    "ACCESS_DENIED",
                    "Patient role required.",
                )

            if upload_request_id is not None:
                _reject(
                    422,
                    "VALIDATION_ERROR",
                    "Only laboratory staff may use upload requests.",
                )

            source = RecordSource.PATIENT

        else:
            if document_type != "report":
                _reject(
                    403,
                    "ACCESS_DENIED",
                    "Only laboratory reports may be uploaded for another patient.",
                )

            await _lab_allowed(
                db,
                user,
                patient_id,
                upload_request_id,
                supersedes_id,
            )

            source = RecordSource.LAB_STAFF

    parent = None

    if verification_application_id is not None:
        from app.modules.verification.models import VerificationApplication

        parent = await db.scalar(
            select(VerificationApplication).where(
                VerificationApplication.id == verification_application_id,
                VerificationApplication.user_id == user.id,
                VerificationApplication.status.in_(
                    [
                        "not_submitted",
                        "pending",
                        "more_info_requested",
                    ]
                ),
            )
        )

        if parent is None:
            _reject(
                403,
                "ACCESS_DENIED",
                "Verification application is not accessible.",
            )

    previous = None

    if supersedes_id is not None:
        previous = await repository.document_by_id(
            db,
            supersedes_id,
            lock=True,
        )

        # Corrected 409 API contract error code
        if (
            previous is None
            or previous.status != DocumentStatus.ACTIVE
            or previous.document_type != document_type
        ):
            _reject(
                409,
                "INVALID_STATE",
                "Document cannot be replaced.",
            )

        if previous.owner_user_id != (patient_id or user.id):
            _reject(
                403,
                "ACCESS_DENIED",
                "Document cannot be replaced.",
            )

        if patient_id is not None and user.id != patient_id:
            if not await repository.report_for_document(
                db,
                previous.id,
            ):
                _reject(
                    403,
                    "ACCESS_DENIED",
                    "Only the issuing lab may correct this report.",
                )

        elif previous.uploaded_by != user.id:
            _reject(
                403,
                "ACCESS_DENIED",
                "Document cannot be replaced.",
            )

        replacement_exists = await db.scalar(
            select(Document.id)
            .where(Document.supersedes_id == previous.id)
            .limit(1)
        )

        # Corrected 409 API contract error code
        if replacement_exists and not stage_for_report:
            _reject(
                409,
                "INVALID_STATE",
                "A replacement already exists.",
            )

    replay_scope = None
    replay_digest = None
    if idempotency_key is not None:
        idempotency_key = str(idempotency_key)
    if idempotency_key is not None and document_type != "report":
        # ML-164 only: authorize using the existing checks above, and never alter
        # laboratory/verification/correction upload semantics.
        if (patient_id != user.id or document_type != "prescription"
                or upload_request_id is not None or verification_application_id is not None
                or supersedes_id is not None or correction_reason is not None or stage_for_report):
            _reject(422, "VALIDATION_ERROR",
                    "Upload retries require own original prescription evidence.")
        if not 8 <= len(idempotency_key) <= 128:
            _reject(422, "VALIDATION_ERROR", "Invalid upload retry key.")
        content = hashlib.sha256()
        try:
            while chunk := await upload.read(1024 * 1024):
                content.update(chunk)
        finally:
            await upload.seek(0)
        replay_digest = request_digest({
            "document_type": document_type, "media_type": media_type,
            "filename": Path(upload.filename or "document").name[:255],
        }, files={"file": content.hexdigest()})
        replay_scope = IdempotencyScope(
            "user", user.id, "uploadPatientPrescriptionEvidence", str(patient_id), idempotency_key
        )
        try:
            previous_response = await lock_and_replay(
                db, replay_scope, replay_digest, _fetch_upload_replay
            )
        except IdempotencyConflict:
            _reject(409, "IDEMPOTENCY_CONFLICT",
                    "Upload retry key was used for different evidence.")
        if previous_response is not None:
            return previous_response["response_body"]
    document_id = uuid4()
    upload_fingerprint = None

    if idempotency_key is not None and document_type == "report":
        try:
            report_retry_key = UUID(str(idempotency_key))
        except ValueError:
            _reject(422, "VALIDATION_ERROR", "Report upload retry keys must be UUIDs.")
        patient_replacement_upload = (
            patient_id == user.id
            and supersedes_id is None
            and not stage_for_report
        )
        laboratory_correction_upload = (
            patient_id is not None
            and patient_id != user.id
            and supersedes_id is not None
            and stage_for_report
        )

        if (
            patient_id is None
            or document_type != "report"
            or upload_request_id is not None
            or verification_application_id is not None
            or correction_reason is not None
            or not (
                patient_replacement_upload
                or laboratory_correction_upload
            )
        ):
            _reject(
                422,
                "VALIDATION_ERROR",
                "Idempotency is supported for report replacement uploads only.",
            )

        document_id = uuid5(
            user.id,
            f"report-correction-upload:{report_retry_key}",
        )
        lock_id = int.from_bytes(
            hashlib.sha256(document_id.bytes).digest()[:8],
            byteorder="big",
            signed=True,
        )
        await db.execute(
            text("SELECT pg_advisory_xact_lock(:lock_id)"),
            {"lock_id": lock_id},
        )

        upload_fingerprint = await _correction_upload_fingerprint(
            upload,
            patient_id=patient_id,
            document_type=document_type,
            media_type=media_type,
            supersedes_id=supersedes_id,
            stage_for_report=stage_for_report,
        )

        existing = await repository.document_by_id(db, document_id)
        if existing is not None:
            if (
                existing.uploaded_by != user.id
                or existing.upload_fingerprint != upload_fingerprint
            ):
                _reject(
                    409,
                    "INVALID_STATE",
                    "The upload key was already used with different content.",
                )
            if existing.status != DocumentStatus.ACTIVE:
                _reject(
                    409,
                    "INVALID_STATE",
                    "The uploaded document is no longer active.",
                )
            return existing

    key = None
    commit_started = False

    try:
        key, byte_size, digest = await storage.save(upload)

        doc = Document(
            id=document_id,
            upload_fingerprint=upload_fingerprint,
            owner_user_id=patient_id or user.id,
            patient_user_id=patient_id,
            uploaded_by=user.id,
            source=source,
            document_type=document_type,
            staged_report_request_id=upload_request_id if stage_for_report else None,
            original_filename=Path(
                upload.filename or "document"
            ).name[:255],
            storage_key=key,
            media_type=media_type,
            byte_size=byte_size,
            sha256=digest,
            status=DocumentStatus.ACTIVE,
            supersedes_id=supersedes_id,
        )

        db.add(doc)

        if (
                patient_id is not None
                and user.id != patient_id
                and document_type == "report"
                and not stage_for_report
        ):
            await _persist_lab_report(
                db,
                user,
                doc,
                patient_id=patient_id,
                upload_request_id=upload_request_id,
                supersedes_id=supersedes_id,
                correction_reason=correction_reason,
            )

        if previous is not None and not stage_for_report:
            previous.status = DocumentStatus.SUPERSEDED

        if parent is not None:
            db.add(
                VerificationApplicationDocument(
                    application_id=parent.id,
                    document_id=doc.id,
                    attached_by=user.id,
                )
            )

        await _audit(
            db,
            user,
            "document.upload",
            doc.id,
            request_id,
        )

        await db.flush()
        await db.refresh(doc)
        if replay_scope is not None:
            await save_success(db, replay_scope, replay_digest, 201,
                               DocumentRead.model_validate(doc).model_dump(mode="json"))
        # A failed commit can have succeeded on the server before the connection
        # was lost. Never delete its file until the database state is known.
        commit_started = True
        await db.commit()

        return doc

    except Exception:
        try:
            await db.rollback()
        except Exception:
            # Rollback exceptions may include SQL parameters or document context.
            logger.error("Could not roll back failed document upload")

        if key is not None and not commit_started:
            try:
                await storage.delete(key)
            except OSError:
                # Storage exceptions can contain private paths or object keys.
                logger.error("Could not clean up failed private document upload")

        if key is not None and commit_started:
            logger.warning("Document upload commit outcome unknown; reconciliation required")

        raise


async def _fetch_upload_replay(db, statement, **params):
    return (await db.execute(text(statement), params)).mappings().first()


async def _doctor_can_read(
    db: AsyncSession,
    user: User,
    patient_id: UUID,
    category: str,
) -> bool:

    grants = (
        await db.scalars(
            select(AccessGrant.organization_id)
            .join(
                GrantCategory,
                GrantCategory.grant_id == AccessGrant.id,
            )
            .where(
                AccessGrant.patient_user_id == patient_id,
                AccessGrant.professional_user_id == user.id,
                GrantCategory.category == category,
            )
        )
    ).all()

    for org in grants:
        try:
            await require_doctor_grant(
                db,
                user,
                patient_id,
                org,
                category,
            )
            return True

        except HTTPException as exc:
            if exc.status_code == 403:
                continue

            raise

    return False


async def _authorized(
    db: AsyncSession,
    user: User,
    doc: Document,
) -> bool:

    # Verification evidence cannot be read using patient grants.
    if doc.document_type == "verification_evidence":
        if doc.owner_user_id == user.id:
            return True

        parent = await repository.verification_for_document(
            db,
            doc.id,
        )

        return (
            parent is not None
            and await _has_role(
                db,
                user,
                "admin",
                "super_admin",
            )
            and user.status == "active"
        )

    report = await repository.report_for_document(
        db,
        doc.id,
    )

    prescription = await repository.prescription_for_document(
        db,
        doc.id,
    )

    if report is None and prescription is None:
        # No parent resource: uploader only
        return doc.uploaded_by == user.id

    if report is not None:
        if report.patient_user_id != doc.patient_user_id:
            return False

        if report.patient_user_id == user.id:
            return True

        if (
            report.uploaded_by == user.id
            and report.laboratory_id is not None
        ):
            try:
                await require_verified_membership(
                    db,
                    user,
                    "lab_staff",
                    report.laboratory_id,
                )
                return True

            except HTTPException as exc:
                if exc.status_code != 403:
                    raise

        return await _doctor_can_read(
            db,
            user,
            report.patient_user_id,
            "reports",
        )

    if prescription is not None:
        if prescription.patient_user_id != doc.patient_user_id:
            return False

        if prescription.patient_user_id == user.id:
            return True

        return await _doctor_can_read(
            db,
            user,
            prescription.patient_user_id,
            "prescriptions",
        )

    return False


async def permitted_document(
    db: AsyncSession,
    user: User,
    document_id: UUID,
    request_id: str,
    *,
    content: bool = False,
) -> Document:

    if user.status not in {"active", "pending"}:
        _reject(access_denied=True)

    doc = await repository.document_by_id(
        db,
        document_id,
    )

    if (
        doc is None
        or doc.status in {
            DocumentStatus.QUARANTINED,
            DocumentStatus.WITHDRAWN,
        }
    ):
        _reject()

    if not await _authorized(db, user, doc):
        # Avoid revealing document existence.
        _reject(access_denied=True)

    await _audit(
        db,
        user,
        "document.download" if content else "document.metadata_read",
        doc.id,
        request_id,
    )

    await db.commit()

    return doc
