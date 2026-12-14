"""Single-claim prescription sharing, with explicit patient confirmation."""

import hashlib
import secrets
from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

from sqlalchemy import case, func, select

from app.modules.audit.service import append_event
from app.modules.clinical_records.repository import current_roles
from app.modules.dispensing.models import DispensingEventsModel, DispensingItemsModel
from app.modules.identity.models import User
from app.modules.notifications.repository import create_notification
from app.modules.organizations.models import Organization, OrganizationMembership
from app.modules.prescriptions.core_models import Prescription, PrescriptionItem
from app.modules.prescriptions.lifecycle import fail
from app.modules.prescriptions.models import PrescriptionSharesModel as Share
from app.modules.prescriptions.share_schemas import PrescriptionItemsRead, PrescriptionSharesRead
from app.modules.profiles.models import PatientProfile, ProfessionalProfile


def token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def effective_status(share, now):
    if share.status in ("revoked", "expired"):
        return str(share.status)
    expiry = (
        share.confirmed_access_expires_at if share.status == "confirmed" else share.claim_expires_at
    )
    return "expired" if expiry <= now else str(share.status)


async def clock(db):
    return await db.scalar(select(func.clock_timestamp()))


async def actor_check(db, actor, request, role):
    if actor is None:
        fail(request, 403, "ACCESS_DENIED", "Permission denied.")
    user = await db.scalar(select(User).where(User.id == actor.id).with_for_update(read=True))
    if user is None or user.status != "active" or role not in await current_roles(db, actor.id):
        fail(request, 403, "ACCESS_DENIED", "Permission denied.")
    if role == "patient":
        ok = await db.get(PatientProfile, actor.id)
    else:
        ok = await db.scalar(
            select(ProfessionalProfile)
            .where(
                ProfessionalProfile.user_id == actor.id,
                ProfessionalProfile.role == "pharmacist",
                ProfessionalProfile.verification_status == "approved",
            )
            .with_for_update(read=True)
        )
    if ok is None:
        fail(request, 403, "ACCESS_DENIED", "Permission denied.")


async def pharmacy_check(db, actor, request, organization_id):
    await actor_check(db, actor, request, "pharmacist")
    ok = await db.scalar(
        select(OrganizationMembership.id)
        .join(Organization)
        .where(
            OrganizationMembership.user_id == actor.id,
            OrganizationMembership.organization_id == organization_id,
            OrganizationMembership.role == "pharmacist",
            OrganizationMembership.status == "approved",
            Organization.status == "active",
            Organization.type == "pharmacy",
        )
        .with_for_update(read=True, of=(Organization, OrganizationMembership))
    )
    if ok is None:
        fail(request, 403, "ACCESS_DENIED", "An active pharmacy membership is required.")


async def audit(db, actor, request, share, action):
    await append_event(
        db,
        action="prescription.share." + action,
        target_type="prescription_share",
        target_id=share.id,
        actor_user_id=actor.id,
        outcome="success",
        request_id=getattr(request.state, "request_id", "ml156"),
        metadata={"status": str(share.status)},
    )


async def detail(db, share):
    now = await clock(db)
    data = PrescriptionSharesRead.model_validate(share).model_dump()
    data["status"] = effective_status(share, now)
    result = {"share": data, "access_expires_at": share.confirmed_access_expires_at}
    if share.claimed_by:
        user = await db.get(User, share.claimed_by)
        profile = await db.get(ProfessionalProfile, share.claimed_by)
        org = await db.get(Organization, share.claimed_organization_id)
        result["pharmacist"] = dict(
            user_id=user.id,
            display_name=user.display_name,
            role="pharmacist",
            verification_status=profile.verification_status,
            organization_id=org.id,
            organization_name=org.name,
        )
    return result


async def lock_share(db, request, share_id):
    # Match lifecycle lock order: prescription first, share second.
    rx_id = await db.scalar(select(Share.prescription_id).where(Share.id == share_id))
    rx = await db.scalar(select(Prescription).where(Prescription.id == rx_id).with_for_update())
    share = await db.scalar(select(Share).where(Share.id == share_id).with_for_update())
    if rx is None or share is None:
        fail(request, 404, "RESOURCE_NOT_FOUND", "Share not found.")
    return rx, share


def active_rx(request, rx):
    if rx.status != "active" or rx.source != "doctor" or rx.issued_at is None:
        fail(request)


async def create(db, actor, request, payload):
    await actor_check(db, actor, request, "patient")
    rx = await db.scalar(
        select(Prescription).where(Prescription.id == payload.prescription_id).with_for_update()
    )
    if rx is None:
        fail(request, 404, "RESOURCE_NOT_FOUND", "Prescription not found.")
    if rx.patient_user_id != actor.id:
        request.state.audit_access_denied = True
        fail(request, 404, "RESOURCE_NOT_FOUND", "Prescription not found.")
    active_rx(request, rx)
    now = await clock(db)
    token = secrets.token_urlsafe(32)
    share = Share(
        id=uuid4(),
        prescription_id=rx.id,
        patient_user_id=actor.id,
        claim_token_hash=token_hash(token),
        status="created",
        created_at=now,
        claim_expires_at=now + timedelta(minutes=15),
    )
    db.add(share)
    await db.flush()
    await audit(db, actor, request, share, "created")
    result = dict(
        share=PrescriptionSharesRead.model_validate(share),
        claim_token=token,
        claim_expires_at=share.claim_expires_at,
    )
    await db.commit()
    return result


async def claim(db, actor, request, payload):
    await pharmacy_check(db, actor, request, payload.organization_id)
    share_id = await db.scalar(
        select(Share.id).where(Share.claim_token_hash == token_hash(payload.claim_token))
    )
    if share_id is None:
        fail(request, 404, "RESOURCE_NOT_FOUND", "Share not found.")
    rx, share = await lock_share(db, request, share_id)
    active_rx(request, rx)
    now = await clock(db)
    if effective_status(share, now) != "created":
        fail(request)
    share.claimed_by, share.claimed_organization_id = actor.id, payload.organization_id
    share.claimed_at, share.status = now, "claimed"
    await db.flush()
    await audit(db, actor, request, share, "claimed")
    await create_notification(
        db,
        user_id=share.patient_user_id,
        notification_type="prescription_share_claimed",
        title="Pharmacy is waiting for your confirmation",
        body="A pharmacist has claimed your prescription share code. Open Prescription sharing to verify the pharmacy and confirm access.",
        related_type="prescription_share",
        related_id=share.id,
        dedupe_key=f"prescription_share_claimed:{share.id}",
    )
    result = await detail(db, share)
    await db.commit()
    return result


async def operate(db, actor, request, share_id, action, payload=None):
    rx, share = await lock_share(db, request, share_id)
    if action in ("confirm", "revoke") or actor.id == share.patient_user_id:
        await actor_check(db, actor, request, "patient")
        if actor.id != share.patient_user_id:
            request.state.audit_access_denied = True
            fail(request, 404, "RESOURCE_NOT_FOUND", "Share not found.")
    elif actor.id == share.claimed_by:
        await pharmacy_check(db, actor, request, share.claimed_organization_id)
    else:
        request.state.audit_access_denied = True
        fail(request, 404, "RESOURCE_NOT_FOUND", "Share not found.")
    now = await clock(db)
    if action == "confirm":
        if share.claimed_by is None:
            fail(request)
        await pharmacy_check(
            db, await db.get(User, share.claimed_by), request, share.claimed_organization_id
        )
        active_rx(request, rx)
        if effective_status(share, now) != "claimed":
            fail(request)
        now = await clock(db)
        if share.claim_expires_at <= now:
            fail(request)
        share.status, share.confirmed_at = "confirmed", now
        share.confirmed_access_expires_at = now + timedelta(hours=24)
    elif action == "revoke":
        if share.status != "revoked":
            share.status, share.revoked_at, share.revocation_reason = "revoked", now, payload.reason
        else:
            return await detail(db, share)
    elif action == "prescription":
        if actor.id != share.claimed_by:
            fail(request, 403, "ACCESS_DENIED", "Permission denied.")
        active_rx(request, rx)
        if effective_status(share, await clock(db)) != "confirmed":
            fail(
                request,
                403,
                "ACCESS_DENIED",
                "Prescription access has expired or is not confirmed.",
            )
        items = (
            await db.scalars(
                select(PrescriptionItem)
                .where(PrescriptionItem.prescription_id == rx.id)
                .order_by(PrescriptionItem.created_at, PrescriptionItem.id)
            )
        ).all()
        output = []
        for item in items:
            # Reversal events are inverse quantities, retained as separate events.
            dispensed = await db.scalar(
                select(
                    func.coalesce(
                        func.sum(
                            case(
                                (
                                    DispensingEventsModel.reversal_of_id.is_not(None),
                                    -DispensingItemsModel.quantity,
                                ),
                                else_=DispensingItemsModel.quantity,
                            )
                        ),
                        0,
                    )
                )
                .join(
                    DispensingEventsModel, DispensingEventsModel.id == DispensingItemsModel.event_id
                )
                .where(DispensingItemsModel.prescription_item_id == item.id)
            )
            output.append(
                dict(
                    item=PrescriptionItemsRead.model_validate(item),
                    dispensed_quantity=dispensed,
                    remaining_quantity=max(Decimal(0), (item.quantity or Decimal(0)) - dispensed),
                )
            )
        patient, issuer, patient_profile = (
            await db.get(User, rx.patient_user_id),
            await db.get(User, rx.prescriber_user_id),
            await db.get(PatientProfile, rx.patient_user_id),
        )
        profile = await db.get(ProfessionalProfile, issuer.id)
        result = dict(
            prescription_id=rx.id,
            source="doctor",
            status="active",
            patient=dict(
                patient_user_id=patient.id,
                display_name=patient.display_name,
                date_of_birth=patient_profile.date_of_birth if patient_profile else None,
            ),
            issuer=dict(
                user_id=issuer.id,
                display_name=issuer.display_name,
                role="doctor",
                verification_status=profile.verification_status,
            ),
            items=output,
        )
        await audit(db, actor, request, share, "prescription_read")
        await db.commit()
        return result
    await db.flush()
    if action != "read":
        await audit(db, actor, request, share, action)
    result = await detail(db, share)
    await db.commit()
    return result


async def listing(db, actor, request, page, page_size, *, pharmacist=False):
    await actor_check(db, actor, request, "pharmacist" if pharmacist else "patient")
    scope = [Share.patient_user_id == actor.id]
    if pharmacist:
        pharmacies = (
            select(OrganizationMembership.organization_id)
            .join(Organization)
            .where(
                OrganizationMembership.user_id == actor.id,
                OrganizationMembership.role == "pharmacist",
                OrganizationMembership.status == "approved",
                Organization.status == "active",
                Organization.type == "pharmacy",
            )
        )
        scope = [Share.claimed_by == actor.id, Share.claimed_organization_id.in_(pharmacies)]
    total = await db.scalar(select(func.count()).select_from(Share).where(*scope))
    shares = (
        await db.scalars(
            select(Share)
            .where(*scope)
            .order_by(Share.created_at.desc(), Share.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    ).all()
    return dict(
        items=[await detail(db, row) for row in shares], page=page, page_size=page_size, total=total
    )
