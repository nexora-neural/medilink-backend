"""Atomic dispensing, retained inverse events and current authorization."""

import hashlib
import json
from functools import wraps
from uuid import uuid4

from sqlalchemy import select

from app.core.idempotency import (
    IdempotencyConflict,
    IdempotencyScope,
    lock_and_replay,
    request_digest,
    save_success,
)
from app.modules.audit.service import append_event
from app.modules.dispensing import repository as repo
from app.modules.dispensing.models import DispensingEventsModel as Event
from app.modules.dispensing.models import DispensingItemsModel as Item
from app.modules.dispensing.schemas import DispenseDetail, DispenseHistory
from app.modules.identity.auth import AuthenticationError
from app.modules.organizations.models import Organization, OrganizationMembership
from app.modules.prescriptions.access import require_prescription_access
from app.modules.prescriptions.core_models import Prescription
from app.modules.prescriptions.lifecycle import fail
from app.modules.prescriptions.models import PrescriptionSharesModel as Share
from app.modules.prescriptions.sharing import (
    active_rx,
    actor_check,
    clock,
    effective_status,
    pharmacy_check,
)


def rollback_on_error(function):
    @wraps(function)
    async def wrapped(db, *args, **kwargs):
        try:
            return await function(db, *args, **kwargs)
        except Exception:
            await db.rollback()
            raise

    return wrapped


async def replay(db, actor, request, operation, target, key, payload):
    scope = IdempotencyScope("user", actor.id, operation, str(target), key)
    digest = request_digest(payload.model_dump(mode="json"))
    try:
        previous = await lock_and_replay(db, scope, digest, repo.fetch_one)
    except IdempotencyConflict:
        fail(request, 409, "IDEMPOTENCY_CONFLICT", "This key was used with a different request.")
    return scope, digest, previous


def request_key(scope):
    # The legacy request_key is globally unique; never store the raw client key.
    return hashlib.sha256(
        json.dumps([str(scope.actor_id), scope.operation, scope.target, scope.key]).encode()
    ).hexdigest()


async def detail(db, event):
    return DispenseDetail(event=event, items=await repo.event_items(db, event.id))


async def persist(db, actor, request, event, quantities, scope, digest):
    db.add(event)
    await db.flush()
    for item in quantities:
        db.add(
            Item(
                id=uuid4(),
                event_id=event.id,
                prescription_item_id=item.prescription_item_id,
                quantity=item.quantity,
                quantity_unit=item.quantity_unit,
            )
        )
    await db.flush()
    await append_event(
        db,
        actor_user_id=actor.id,
        action="dispensing.reversed" if event.reversal_of_id else "dispensing.created",
        target_type="dispensing_event",
        target_id=event.id,
        outcome="success",
        request_id=getattr(request.state, "request_id", "ml169"),
        metadata={"item_count": len(quantities), "organization_id": str(event.organization_id)},
    )
    result = await detail(db, event)
    await save_success(db, scope, digest, 201, result.model_dump(mode="json"))
    await db.commit()
    return result


@rollback_on_error
async def create(db, actor, request, payload, key):
    rx_id = await db.scalar(select(Share.prescription_id).where(Share.id == payload.share_id))
    rx = await repo.lock_prescription(db, rx_id)
    share = await db.scalar(
        select(Share)
        .where(Share.id == payload.share_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if rx is None or share is None or share.claimed_by != actor.id:
        fail(request, 404, "RESOURCE_NOT_FOUND", "Share not found.")
    await pharmacy_check(db, actor, request, payload.organization_id)
    if share.claimed_organization_id != payload.organization_id:
        fail(request, 403, "ACCESS_DENIED", "Share does not authorize this pharmacy.")
    if share.patient_user_id != rx.patient_user_id:
        fail(request, 403, "ACCESS_DENIED", "Share does not authorize this prescription.")
    active_rx(request, rx)
    # Prescription -> share -> items matches sharing/lifecycle locking.
    items = {item.id: item for item in await repo.prescription_items(db, rx.id)}
    if effective_status(share, await clock(db)) != "confirmed":
        fail(request, 403, "ACCESS_DENIED", "A confirmed, unexpired share is required.")
    scope, digest, previous = await replay(
        db, actor, request, "createDispensingEvent", share.id, key, payload
    )
    if previous is not None:
        await db.commit()
        return DispenseDetail.model_validate(previous["response_body"])
    net = await repo.net_quantities(db, rx.id)
    for supplied in payload.items:
        original = items.get(supplied.prescription_item_id)
        if original is None or supplied.quantity_unit != original.quantity_unit:
            fail(request, 422, "VALIDATION_ERROR", "Item and unit must match the prescription.")
        if original.quantity is None or supplied.quantity > original.quantity - net.get(
            original.id, 0
        ):
            fail(request, 409, "QUANTITY_EXCEEDED", "Quantity exceeds the remaining prescription.")
    now = await clock(db)
    if effective_status(share, now) != "confirmed":
        fail(request, 403, "ACCESS_DENIED", "Prescription access has expired.")
    event = Event(
        id=uuid4(),
        prescription_id=rx.id,
        pharmacist_user_id=actor.id,
        organization_id=payload.organization_id,
        share_id=share.id,
        request_key=request_key(scope),
        notes=payload.notes,
        dispensed_at=now,
        created_at=now,
    )
    return await persist(db, actor, request, event, payload.items, scope, digest)


@rollback_on_error
async def reverse(db, actor, request, event_id, payload, key):
    rx_id = await db.scalar(select(Event.prescription_id).where(Event.id == event_id))
    rx = await repo.lock_prescription(db, rx_id)
    original = await db.scalar(select(Event).where(Event.id == event_id).with_for_update())
    if rx is None or original is None or original.pharmacist_user_id != actor.id:
        fail(request, 404, "RESOURCE_NOT_FOUND", "Dispensing event not found.")
    await pharmacy_check(db, actor, request, original.organization_id)
    await repo.prescription_items(db, rx.id)
    scope, digest, previous = await replay(
        db, actor, request, "reverseDispensingEvent", event_id, key, payload
    )
    if previous is not None:
        await db.commit()
        return DispenseDetail.model_validate(previous["response_body"])
    if (
        original.reversal_of_id is not None
        or await db.scalar(select(Event.id).where(Event.reversal_of_id == event_id)) is not None
    ):
        fail(request, 409, "INVALID_STATE", "Only an unreversed original event may be reversed.")
    quantities = await repo.event_items(db, event_id)
    now = await clock(db)
    event = Event(
        id=uuid4(),
        prescription_id=rx.id,
        pharmacist_user_id=actor.id,
        organization_id=original.organization_id,
        share_id=original.share_id,
        request_key=request_key(scope),
        reversal_of_id=event_id,
        reason=payload.reason,
        dispensed_at=now,
        created_at=now,
    )
    # Reversal discloses only retained event fields, even after grant expiry.
    return await persist(db, actor, request, event, quantities, scope, digest)


@rollback_on_error
async def own_history(db, actor, request, page, page_size):
    await actor_check(db, actor, request, "pharmacist")
    memberships = list(
        (
            await db.scalars(
                select(OrganizationMembership.organization_id)
                .join(Organization)
                .where(
                    OrganizationMembership.user_id == actor.id,
                    OrganizationMembership.role == "pharmacist",
                    OrganizationMembership.status == "approved",
                    Organization.status == "active",
                    Organization.type == "pharmacy",
                )
                .order_by(OrganizationMembership.organization_id)
                .with_for_update(read=True, of=(Organization, OrganizationMembership))
            )
        ).all()
    )
    if not memberships:
        fail(request, 403, "ACCESS_DENIED", "An active pharmacy membership is required.")
    events, total = await repo.page(
        db,
        (Event.pharmacist_user_id == actor.id) & Event.organization_id.in_(memberships),
        page,
        page_size,
    )
    results = [
        DispenseHistory(
            id=event.id,
            prescription_reference=event.prescription_id,
            organization_id=event.organization_id,
            dispensed_at=event.dispensed_at,
            reversal_of_id=event.reversal_of_id,
            reason=event.reason if event.reversal_of_id else None,
            items=await repo.event_items(db, event.id),
        )
        for event in events
    ]
    return dict(items=results, page=page, page_size=page_size, total=total)


@rollback_on_error
async def patient_history(db, actor, request, patient_id, page, page_size):
    try:
        await require_prescription_access(db, user=actor, request=request, patient_id=patient_id)
    except AuthenticationError as exc:
        if exc.status_code == 403 and actor.id != patient_id:
            fail(request, 404, "RESOURCE_NOT_FOUND", "Patient history not found.")
        raise
    events, total = await repo.page(
        db,
        Event.prescription_id.in_(
            select(Prescription.id).where(Prescription.patient_user_id == patient_id)
        ),
        page,
        page_size,
    )
    return dict(
        items=[await detail(db, event) for event in events],
        page=page,
        page_size=page_size,
        total=total,
    )
