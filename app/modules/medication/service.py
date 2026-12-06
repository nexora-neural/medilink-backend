"""Confirmed reminder schedules; clinical instructions are never changed here."""

from datetime import datetime, time, timedelta
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.audit.service import append_event
from app.modules.consent.models import AccessGrant, GrantCategory
from app.modules.identity.authorization import (
    require_verified_professional,
)
from app.modules.identity.models import Role, User, UserRole
from app.modules.medication import repository
from app.modules.medication.enum import DoseStatus, ScheduleStatus
from app.modules.medication.frequency import DAILY_COUNTS
from app.modules.medication.models import (
    DoseOccurrence,
    MedicationLog,
    MedicationSchedule,
    ScheduleStatusChange,
)
from app.modules.medication.schemas import (
    DoseOccurrenceListQuery,
    DoseOccurrencesRead,
    DoseOccurrencesReadPage,
    ScheduleDetail,
    ScheduleDetailPage,
    ScheduleInput,
    SnoozeInput,
)
from app.modules.organizations.models import Organization, OrganizationMembership
from app.modules.profiles.models import PatientProfile, ProfessionalProfile


class MedicationScheduleError(Exception):
    def __init__(self, status: int, code: str, message: str):
        self.status, self.code, self.message = status, code, message
        super().__init__(message)

class ConcealedMedicationAccessDenied(MedicationScheduleError):
    """Conceal foreign medication access as a not-found response."""

    def __init__(self):
        super().__init__(
            404,
            "RESOURCE_NOT_FOUND",
            "Medication resource was not found.",
        )
        self.access_denied = True


def error(status, code, message):
    raise MedicationScheduleError(status, code, message)


def missing():
    error(404, "RESOURCE_NOT_FOUND", "Medication resource was not found.")


async def active_roles(session, actor_id):
    status = await session.scalar(
        select(User.status).where(User.id == actor_id).with_for_update(read=True)
    )
    if status != "active":
        error(403, "ACCOUNT_INACTIVE", "An active account is required.")
    return set(
        (
            await session.scalars(
                select(Role.code)
                .join(
                    UserRole,
                    UserRole.role_id == Role.id,
                )
                .where(UserRole.user_id == actor_id, UserRole.revoked_at.is_(None))
                .with_for_update(read=True, of=UserRole)
            )
        ).all()
    )


async def patient_actor(session, actor_id, patient_id):
    roles = await active_roles(session, actor_id)

    if actor_id != patient_id:
        raise ConcealedMedicationAccessDenied()

    if "patient" not in roles:
        error(403, "ACCESS_DENIED", "A current Patient role is required.")

    if await session.get(PatientProfile, patient_id) is None:
        missing()


async def read_access(session, actor, patient_id):
    roles = await active_roles(session, actor.id)
    if actor.id == patient_id and "patient" in roles:
        if await session.get(PatientProfile, patient_id) is None:
            missing()
        return
    if "doctor" not in roles:
        raise ConcealedMedicationAccessDenied()

    await require_verified_professional(session, actor, "doctor")
    profile = await session.scalar(
        select(ProfessionalProfile.user_id)
        .where(
            ProfessionalProfile.user_id == actor.id,
            ProfessionalProfile.role == "doctor",
            ProfessionalProfile.verification_status == "approved",
        )
        .with_for_update(read=True)
    )
    if profile is None:
        error(403, "VERIFICATION_REQUIRED", "Doctor verification is required.")
    grants = (
        await session.scalars(
            select(AccessGrant)
            .join(
                GrantCategory,
                GrantCategory.grant_id == AccessGrant.id,
            )
            .where(
                AccessGrant.patient_user_id == patient_id,
                AccessGrant.professional_user_id == actor.id,
                AccessGrant.status == "active",
                AccessGrant.revoked_at.is_(None),
                GrantCategory.category == "medication_logs",
            )
            .order_by(AccessGrant.id)
            .with_for_update(read=True, of=(AccessGrant, GrantCategory))
        )
    ).all()
    for grant in grants:
        if grant.organization_id is not None:
            membership = await session.scalar(
                select(OrganizationMembership.id)
                .join(
                    Organization,
                    Organization.id == OrganizationMembership.organization_id,
                )
                .where(
                    OrganizationMembership.user_id == actor.id,
                    OrganizationMembership.organization_id == grant.organization_id,
                    OrganizationMembership.role == "doctor",
                    OrganizationMembership.status == "approved",
                    Organization.status == "active",
                )
                .with_for_update(read=True, of=(Organization, OrganizationMembership))
            )
            if membership is None:
                continue
        now = await session.scalar(select(func.clock_timestamp()))
        if grant.starts_at <= now < grant.expires_at:
            patient_status = await session.scalar(
                select(User.status).where(User.id == patient_id).with_for_update(read=True)
            )
            if patient_status != "active":
                error(403, "ACCOUNT_INACTIVE", "Patient account is inactive.")
            return
    # No currently valid medication_logs grant is an authorization denial,
    # not an absent resource. Keep the public 404 while preserving audit
    # classification through ScheduleRoute.
    raise ConcealedMedicationAccessDenied()


def validate_course(item, prescription, payload, now):
    if prescription.status != "active" or prescription.issued_at is None:
        error(409, "INVALID_STATE", "An active confirmed or issued prescription is required.")
    frequency = " ".join(item.frequency.lower().split())
    count = DAILY_COUNTS.get(frequency)
    if item.is_prn or count is None:
        error(422, "VALIDATION_ERROR", "Only daily fixed-time, non-PRN instructions are supported.")
    if len(payload.times) != count:
        error(422, "VALIDATION_ERROR", "Reminder count must match the prescribed daily frequency.")
    zone = ZoneInfo(payload.timezone)
    course_start = prescription.starts_on or prescription.issued_at.astimezone(zone).date()
    lower = datetime.combine(course_start, time.min, zone)
    upper_dates = []
    if prescription.ends_on is not None:
        upper_dates.append(prescription.ends_on + timedelta(days=1))
    if item.duration_days is not None:
        upper_dates.append(course_start + timedelta(days=item.duration_days))
    upper = datetime.combine(min(upper_dates), time.min, zone) if upper_dates else None
    if payload.starts_at < lower or (upper is not None and payload.starts_at >= upper):
        error(422, "VALIDATION_ERROR", "Schedule start is outside the prescription course.")
    if upper is not None and (payload.ends_at is None or payload.ends_at > upper):
        error(422, "VALIDATION_ERROR", "Confirm an end within the prescription course.")
    if payload.ends_at is not None and payload.ends_at <= now:
        error(422, "VALIDATION_ERROR", "The confirmed reminder course has already ended.")


async def detail(session, schedule, source):
    return ScheduleDetail(
        schedule=schedule,
        times=await repository.get_schedule_times(session, schedule.id),
        prescription_source=source,
    )


async def list_schedules(session, actor, patient_id, query, request_id):
    try:
        await read_access(session, actor, patient_id)
        rows, total = await repository.list_schedules(session, patient_id, query)
        times = await repository.times_for_schedules(session, [row.id for row, _ in rows])
        result = ScheduleDetailPage(
            items=[
                ScheduleDetail(
                    schedule=row, times=times.get(row.id, []), prescription_source=source
                )
                for row, source in rows
            ],
            page=query.page,
            page_size=query.page_size,
            total=total,
        )
        await append_event(
            session,
            action="medication_schedule.listed",
            target_type="patient_record",
            target_id=patient_id,
            actor_user_id=actor.id,
            outcome="success",
            request_id=request_id,
            metadata={"result_count": len(rows)},
        )
        await session.commit()
        return result
    except Exception:
        await session.rollback()
        raise


async def list_occurrences(session, actor, patient_id, query: DoseOccurrenceListQuery, request_id):
    try:
        await read_access(session, actor, patient_id)
        rows, total = await repository.list_occurrences(session, patient_id, query)
        result = DoseOccurrencesReadPage(
            items=rows,
            page=query.page,
            page_size=query.page_size,
            total=total,
        )
        await append_event(
            session,
            action="dose_occurrence.listed",
            target_type="patient_record",
            target_id=patient_id,
            actor_user_id=actor.id,
            outcome="success",
            request_id=request_id,
            metadata={"result_count": len(rows)},
        )
        await session.commit()
        return result
    except Exception:
        await session.rollback()
        raise


async def snooze_occurrence(session, actor, occurrence_id, payload: SnoozeInput, request_id):
    try:
        occurrence_ref = await session.get(DoseOccurrence, occurrence_id)
        if occurrence_ref is None:
            missing()

        # Keep the same parent prescription -> item -> schedule -> occurrence
        # lock order used by schedule replacement and stopping.
        schedule, _item, _prescription = await owned_context(
            session, occurrence_ref.schedule_id, actor.id
        )
        occurrence = await repository.lock_occurrence(session, occurrence_id)
        if occurrence is None or occurrence.schedule_id != schedule.id:
            missing()

        now = await session.scalar(select(func.clock_timestamp()))
        has_log = await session.scalar(
            select(MedicationLog.id)
            .where(MedicationLog.dose_occurrence_id == occurrence.id)
            .limit(1)
        )
        if (
            schedule.status != ScheduleStatus.ACTIVE
            or (schedule.ends_at is not None and schedule.ends_at <= now)
            or occurrence.status not in {DoseStatus.DUE, DoseStatus.UNREPORTED}
            or occurrence.scheduled_for > now
            or occurrence.scheduled_for < schedule.starts_at
            or (schedule.ends_at is not None and occurrence.scheduled_for >= schedule.ends_at)
            or has_log is not None
        ):
            error(409, "INVALID_STATE", "This dose occurrence cannot be snoozed.")

        snoozed_until = payload.snoozed_until
        if snoozed_until <= now:
            error(422, "VALIDATION_ERROR", "snoozed_until must be in the future.")
        if snoozed_until > now + timedelta(hours=24):
            error(422, "VALIDATION_ERROR", "snoozed_until cannot be more than 24 hours away.")
        if snoozed_until < schedule.starts_at or (
            schedule.ends_at is not None and snoozed_until >= schedule.ends_at
        ):
            error(422, "VALIDATION_ERROR", "snoozed_until must be within the schedule window.")

        occurrence.snoozed_until = snoozed_until
        await append_event(
            session,
            action="dose_occurrence.snoozed",
            target_type="dose_occurrence",
            target_id=occurrence.id,
            actor_user_id=actor.id,
            outcome="success",
            request_id=request_id,
            metadata={"status": occurrence.status},
        )
        result = DoseOccurrencesRead.model_validate(occurrence)
        await session.commit()
        return result
    except Exception:
        await session.rollback()
        raise



async def create_schedule(session, actor, patient_id, payload, request_id):
    try:
        await patient_actor(session, actor.id, patient_id)

        context = await repository.lock_item_context(
            session,
            payload.prescription_item_id,
            patient_id,
        )

        if context is None:
            actual_patient_id = (
                await repository.get_prescription_item_patient_id(
                    session,
                    payload.prescription_item_id,
                )
            )

            if actual_patient_id is not None and actual_patient_id != patient_id:
                raise ConcealedMedicationAccessDenied()

            missing()

        item, prescription = context

        now = await session.scalar(select(func.clock_timestamp()))

        validate_course(item, prescription, payload, now)

        if await repository.overlapping_schedule(
            session,
            item.id,
            payload.starts_at,
            payload.ends_at,
        ):
            error(
                409,
                "INVALID_STATE",
                "A schedule already covers this prescription item and period.",
            )

        row = await repository.create_schedule(
            session,
            prescription_item_id=item.id,
            patient_user_id=patient_id,
            timezone=payload.timezone,
            starts_at=payload.starts_at,
            ends_at=payload.ends_at,
            confirmed_at=now,
            times=[time.fromisoformat(v) for v in payload.times],
        )

        result = await detail(session, row, prescription.source)

        await append_event(
            session,
            action="medication_schedule.confirmed",
            target_type="medication_schedule",
            target_id=row.id,
            actor_user_id=actor.id,
            outcome="success",
            request_id=request_id,
            metadata={"source": prescription.source},
        )

        await session.commit()
        return result

    except Exception:
        await session.rollback()
        raise



async def owned_context(session, schedule_id, actor_id):
    await patient_actor(session, actor_id, actor_id)

    # Read ownership without locking, then acquire parent/item locks consistently.
    existing = await session.get(MedicationSchedule, schedule_id)

    if existing is None:
        missing()

    if existing.patient_user_id != actor_id:
        raise ConcealedMedicationAccessDenied()

    context = await repository.lock_item_context(
        session,
        existing.prescription_item_id,
        actor_id,
    )

    if context is None:
        missing()

    schedule = await repository.lock_schedule(session, schedule_id)
    return schedule, context[0], context[1]


def current_version(schedule, expected):
    if schedule.version != expected:
        error(409, "STALE_VERSION", "The schedule has changed. Refresh and try again.")


async def replace_schedule(
    session: AsyncSession,
    *,
    schedule_id: UUID,
    actor_user_id: UUID,
    expected_version: int,
    payload: ScheduleInput,
    request_id: str,
):
    try:
        old, item, prescription = await owned_context(session, schedule_id, actor_user_id)
        current_version(old, expected_version)
        if old.status != ScheduleStatus.ACTIVE:
            error(409, "INVALID_STATE", "Only active schedules can be replaced.")
        if payload.prescription_item_id != old.prescription_item_id:
            error(422, "VALIDATION_ERROR", "A replacement must use the same prescription item.")
        now = await session.scalar(select(func.clock_timestamp()))
        validate_course(item, prescription, payload, now)
        if await repository.overlapping_schedule(
            session, item.id, payload.starts_at, payload.ends_at, exclude_id=old.id
        ):
            error(409, "INVALID_STATE", "Another schedule covers this item and period.")
        await repository.mark_past_unreported(session, old.id, now)
        await repository.cancel_future_occurrences(session, old.id, now)
        await repository.cancel_schedule(session, old)
        new = await repository.create_schedule(
            session,
            prescription_item_id=item.id,
            patient_user_id=actor_user_id,
            timezone=payload.timezone,
            starts_at=payload.starts_at,
            ends_at=payload.ends_at,
            confirmed_at=now,
            times=[time.fromisoformat(v) for v in payload.times],
            previous_schedule_id=old.id,
        )
        await append_event(
            session,
            action="medication_schedule.replaced",
            target_type="medication_schedule",
            target_id=new.id,
            outcome="success",
            request_id=request_id,
            actor_user_id=actor_user_id,
            metadata={
                "previous_schedule_id": str(old.id),
                "previous_version": expected_version,
                "new_version": new.version,
            },
        )
        result = await detail(session, new, prescription.source)
        await session.commit()
        return result
    except Exception:
        await session.rollback()
        raise


async def change_status(session, actor, schedule_id, expected_version, payload, request_id):
    try:
        row, item, prescription = await owned_context(session, schedule_id, actor.id)
        current_version(row, expected_version)
        if row.status == payload.status:
            result = await detail(session, row, prescription.source)
            await session.commit()
            return result
        if row.status in {ScheduleStatus.CANCELLED, ScheduleStatus.COMPLETED}:
            error(409, "INVALID_STATE", "Ended schedules cannot be reactivated or changed.")
        now = await session.scalar(select(func.clock_timestamp()))
        if payload.status == ScheduleStatus.ACTIVE:
            times = await repository.get_schedule_times(session, row.id)
            # Same context and bounds; resume does not infer new dates/times.
            validate_course(
                item,
                prescription,
                ScheduleInput(
                    prescription_item_id=item.id,
                    timezone=row.timezone,
                    starts_at=row.starts_at,
                    ends_at=row.ends_at,
                    times=[v.time_of_day.isoformat() for v in times],
                    confirmed=True,
                ),
                now,
            )
            if await repository.overlapping_schedule(
                session, item.id, row.starts_at, row.ends_at, exclude_id=row.id
            ):
                error(409, "INVALID_STATE", "Another schedule covers this item and period.")
            row.occurrences_generated_through = now
        previous = row.status
        if payload.status in {ScheduleStatus.CANCELLED, ScheduleStatus.COMPLETED}:
            await repository.mark_past_unreported(session, row.id, now)
            await repository.cancel_future_occurrences(session, row.id, now)
        row.status = payload.status
        row.version += 1
        session.add(
            ScheduleStatusChange(
                schedule_id=row.id,
                recorded_by=actor.id,
                previous_status=previous,
                status=row.status,
                reason=payload.reason,
                version=row.version,
            )
        )
        await session.flush()
        await append_event(
            session,
            action="medication_schedule.status_changed",
            target_type="medication_schedule",
            target_id=row.id,
            actor_user_id=actor.id,
            outcome="success",
            request_id=request_id,
            metadata={
                "previous_status": previous,
                "status": row.status,
                "previous_version": expected_version,
                "new_version": row.version,
            },
        )
        result = await detail(session, row, prescription.source)
        await session.commit()
        return result
    except Exception:
        await session.rollback()
        raise


async def write_response(session, actor, occurrence_id, log_id, payload, key, request_id, raw_body):
    from app.core.idempotency import (
        IdempotencyConflict,
        IdempotencyScope,
        lock_and_replay,
        request_digest,
        save_success,
    )
    from app.modules.measurements.repository import fetch_one
    from app.modules.medication.schemas import MedicationLogsRead

    try:
        if log_id is not None:
            old = await session.get(MedicationLog, log_id)
            if old is None:
                missing()
            occurrence_id = old.dose_occurrence_id
        occurrence_ref = await session.get(DoseOccurrence, occurrence_id)
        if occurrence_ref is None:
            missing()
        schedule, item, _ = await owned_context(session, occurrence_ref.schedule_id, actor.id)
        operation = "medilink_075" if log_id else "medilink_074"
        scope = IdempotencyScope("user", actor.id, operation, str(log_id or occurrence_id), key)
        digest = request_digest(raw_body)
        try:
            previous = await lock_and_replay(session, scope, digest, fetch_one)
        except IdempotencyConflict as exc:
            error(409, "IDEMPOTENCY_CONFLICT", str(exc))
        if previous is not None:
            result = MedicationLogsRead.model_validate(previous["response_body"])
            await session.commit()
            return result
        occurrence = await repository.lock_occurrence(session, occurrence_id)
        if occurrence is None or occurrence.schedule_id != schedule.id:
            missing()
        now = await session.scalar(select(func.clock_timestamp()))
        if payload.reported_taken_at is not None and payload.reported_taken_at > now:
            error(422, "VALIDATION_ERROR", "reported_taken_at cannot be in the future.")
        if (
            occurrence.status == DoseStatus.CANCELLED
            or occurrence.scheduled_for > now
            or item.is_prn
        ):
            error(409, "INVALID_STATE", "This dose occurrence cannot be reported.")
        rows = (
            await session.scalars(
                select(MedicationLog).where(MedicationLog.dose_occurrence_id == occurrence_id)
            )
        ).all()
        if log_id is None:
            if rows:
                error(409, "INVALID_STATE", "A response already exists; use a correction.")
        else:
            children = {row.correction_of_id for row in rows if row.correction_of_id is not None}
            heads = [row for row in rows if row.id not in children]
            if len(heads) != 1 or heads[0].id != log_id:
                error(409, "STALE_VERSION", "Only the current response can be corrected.")
        row = MedicationLog(
            dose_occurrence_id=occurrence_id,
            response=payload.response,
            reported_taken_at=payload.reported_taken_at,
            recorded_by=actor.id,
            correction_of_id=log_id,
            correction_reason=payload.correction_reason if log_id else None,
        )
        session.add(row)
        occurrence.status = DoseStatus(payload.response)
        occurrence.snoozed_until = None
        await session.flush()
        await append_event(
            session,
            action="medication_log.corrected" if log_id else "medication_log.created",
            target_type="medication_log",
            target_id=row.id,
            actor_user_id=actor.id,
            outcome="success",
            request_id=request_id,
            metadata={"dose_occurrence_id": str(occurrence_id)},
        )
        result = MedicationLogsRead.model_validate(row)
        await save_success(session, scope, digest, 201, result.model_dump(mode="json"))
        await session.commit()
        return result
    except Exception:
        await session.rollback()
        raise


async def list_responses(session, actor, occurrence_id, page, page_size, request_id):
    from app.modules.medication.schemas import MedicationLogsReadPage

    try:
        occurrence = await session.get(DoseOccurrence, occurrence_id)
        if occurrence is None:
            missing()
        schedule = await session.get(MedicationSchedule, occurrence.schedule_id)
        if schedule is None:
            missing()
        await read_access(session, actor, schedule.patient_user_id)
        query = select(MedicationLog).where(MedicationLog.dose_occurrence_id == occurrence_id)
        total = await session.scalar(
            select(func.count())
            .select_from(MedicationLog)
            .where(MedicationLog.dose_occurrence_id == occurrence_id)
        )
        rows = (
            await session.scalars(
                query.order_by(MedicationLog.recorded_at.desc(), MedicationLog.id.desc())
                .offset(min((page - 1) * page_size, 2**63 - 1))
                .limit(page_size)
            )
        ).all()
        result = MedicationLogsReadPage(items=rows, page=page, page_size=page_size, total=total)
        await append_event(
            session,
            action="medication_log.listed",
            target_type="dose_occurrence",
            target_id=occurrence_id,
            actor_user_id=actor.id,
            outcome="success",
            request_id=request_id,
            metadata={"result_count": len(rows)},
        )
        await session.commit()
        return result
    except Exception:
        await session.rollback()
        raise


async def get_adherence(session, actor, patient_id, query, request_id):
    """Count each eligible occurrence once, using the current correction head."""
    from sqlalchemy.orm import aliased

    from app.modules.medication.schemas import AdherenceRead
    from app.modules.prescriptions.core_models import PrescriptionItem

    try:
        await read_access(session, actor, patient_id)
        now = await session.scalar(select(func.clock_timestamp()))
        child = aliased(MedicationLog)
        # A current log is one that has not been superseded by a correction.
        current_response = (
            select(MedicationLog.response)
            .where(
                MedicationLog.dose_occurrence_id == DoseOccurrence.id,
                ~select(child.id).where(child.correction_of_id == MedicationLog.id).exists(),
            )
            .order_by(MedicationLog.recorded_at.desc(), MedicationLog.id.desc())
            .limit(1)
            .correlate(DoseOccurrence)
            .scalar_subquery()
        )
        eligible_query = (
            select(
                DoseOccurrence.id.label("id"),
                DoseOccurrence.scheduled_for.label("scheduled_for"),
                PrescriptionItem.medicine_name_snapshot.label("medicine"),
                current_response.label("response"),
            )
            .select_from(DoseOccurrence)
            .join(MedicationSchedule, MedicationSchedule.id == DoseOccurrence.schedule_id)
            .join(PrescriptionItem, PrescriptionItem.id == MedicationSchedule.prescription_item_id)
            .where(
                MedicationSchedule.patient_user_id == patient_id,
                PrescriptionItem.is_prn.is_(False),
                DoseOccurrence.status != DoseStatus.CANCELLED,
                DoseOccurrence.scheduled_for >= query.from_,
                DoseOccurrence.scheduled_for < query.to,
                DoseOccurrence.scheduled_for < now,
            )
            .subquery()
        )
        doses = None
        if query.include_doses:
            # Window totals cover the entire eligible set before LIMIT. A single
            # SQL statement keeps the dose preview and totals consistent.
            response = eligible_query.c.response
            rows = (await session.execute(
                select(
                    eligible_query,
                    func.count().filter(response == "taken").over().label("taken"),
                    func.count().filter(response == "skipped").over().label("skipped"),
                    func.count().filter(response.is_(None)).over().label("unreported"),
                )
                .order_by(eligible_query.c.scheduled_for.desc(), eligible_query.c.id.desc())
                .limit(100)
            )).all()
            taken, skipped, unreported = (
                (rows[0].taken, rows[0].skipped, rows[0].unreported) if rows else (0, 0, 0)
            )
            doses = [dict(id=row.id, scheduled_for=row.scheduled_for,
                          medicine=row.medicine, response=row.response or "unreported")
                     for row in rows]
        else:
            counts = (await session.execute(
                select(eligible_query.c.response, func.count())
                .group_by(eligible_query.c.response)
            )).all()
            counts_by_response = {str(response): count for response, count in counts
                                  if response is not None}
            taken = counts_by_response.get("taken", 0)
            skipped = counts_by_response.get("skipped", 0)
            unreported = sum(count for response, count in counts if response is None)
        eligible = taken + skipped + unreported
        result = AdherenceRead(
            period_from=query.from_,
            period_to=query.to,
            taken=taken,
            skipped=skipped,
            unreported=unreported,
            eligible=eligible,
            percentage=(taken * 100.0 / eligible if eligible else None),
            doses=doses,
        )
        await append_event(
            session,
            action="medication_adherence.viewed",
            target_type="patient_record",
            target_id=patient_id,
            actor_user_id=actor.id,
            outcome="success",
            request_id=request_id,
            metadata={},
        )
        await session.commit()
        return result
    except Exception:
        await session.rollback()
        raise
