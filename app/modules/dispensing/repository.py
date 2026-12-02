"""Queries shared by locked dispensing writes and minimal history reads."""

from sqlalchemy import case, func, select, text

from app.modules.dispensing.models import DispensingEventsModel as Event
from app.modules.dispensing.models import DispensingItemsModel as Item
from app.modules.prescriptions.core_models import Prescription, PrescriptionItem


async def fetch_one(db, statement, **params):
    return (await db.execute(text(statement), params)).mappings().first()


async def lock_prescription(db, prescription_id):
    return await db.scalar(
        select(Prescription)
        .where(Prescription.id == prescription_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )


async def prescription_items(db, prescription_id):
    return list(
        (
            await db.scalars(
                select(PrescriptionItem)
                .where(PrescriptionItem.prescription_id == prescription_id)
                .order_by(PrescriptionItem.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).all()
    )


async def event_items(db, event_id):
    return list(
        (await db.scalars(select(Item).where(Item.event_id == event_id).order_by(Item.id))).all()
    )


async def net_quantities(db, prescription_id):
    rows = await db.execute(
        select(
            Item.prescription_item_id,
            func.sum(
                case((Event.reversal_of_id.is_not(None), -Item.quantity), else_=Item.quantity)
            ),
        )
        .join(Event, Event.id == Item.event_id)
        .where(Event.prescription_id == prescription_id)
        .group_by(Item.prescription_item_id)
    )
    return dict(rows.all())


async def page(db, predicate, page, page_size):
    total = await db.scalar(select(func.count()).select_from(Event).where(predicate))
    events = list(
        (
            await db.scalars(
                select(Event)
                .where(predicate)
                .order_by(Event.created_at.desc(), Event.id.desc())
                .offset((page - 1) * page_size)
                .limit(page_size)
            )
        ).all()
    )
    return events, total
