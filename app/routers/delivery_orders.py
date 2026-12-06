from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload

from .. import models, schemas
from ..db import get_db, to_naive_utc, utcnow
from ..services import next_order_no, resequence_batches, sheet_total

router = APIRouter(prefix="/delivery-orders", tags=["delivery orders"])


def order_status(order: models.DeliveryOrder) -> str:
    """The authoritative status is the shipping aggregate itself.

    A delivery order with a registered shipment (and therefore a real batch
    number) is ``shipped``; an order without one is still ``created``
    (待寄). Deriving the value from the loaded collection guarantees the
    status and the shipment details in one response can never disagree,
    even when a read happens while another request is registering a
    shipment.
    """
    return "shipped" if order.shipments else "created"


def _order_out(order: models.DeliveryOrder) -> schemas.DeliveryOrderOut:
    return schemas.DeliveryOrderOut(
        id=order.id,
        order_no=order.order_no,
        candidate_no=order.candidate_no,
        total_score=order.total_score,
        status=order_status(order),
        created_at=order.created_at,
        shipments=[
            schemas.ShipmentOut(
                id=s.id,
                shipped_at=s.shipped_at,
                score_at_ship=s.score_at_ship,
                batch_no=s.batch_no,
                registered_at=s.registered_at,
            )
            for s in order.shipments
        ],
    )


def _order_stmt(order_no: str | None = None):
    """One SELECT that loads an order together with all its shipments.

    The joined eager load keeps the order row and its shipping details in a
    single database statement, so every serialized order is one consistent
    committed snapshot instead of an order read followed by per-order lazy
    shipment queries that could straddle a concurrent registration.
    """
    stmt = select(models.DeliveryOrder).options(
        joinedload(models.DeliveryOrder.shipments)
    )
    if order_no is not None:
        stmt = stmt.where(models.DeliveryOrder.order_no == order_no)
    return stmt


def _get_order_or_404(db: Session, order_no: str) -> models.DeliveryOrder:
    order = db.execute(_order_stmt(order_no=order_no)).scalars().unique().one_or_none()
    if order is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"order {order_no!r} not found")
    return order


@router.post("", response_model=list[schemas.DeliveryOrderOut], status_code=201)
def create_orders(payload: schemas.DeliveryOrderCreate, db: Session = Depends(get_db)):
    """Issue one delivery order per selected candidate, snapshotting the total."""
    sheets = db.execute(
        select(models.AnswerSheet).where(
            models.AnswerSheet.candidate_no.in_(payload.candidate_nos)
        )
    ).scalars().all()
    by_no = {s.candidate_no: s for s in sheets}
    missing = [c for c in payload.candidate_nos if c not in by_no]
    if missing:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            f"no answer sheet for candidates: {', '.join(missing)}",
        )

    open_orders = db.execute(
        select(models.DeliveryOrder)
        .where(models.DeliveryOrder.candidate_no.in_(payload.candidate_nos))
        .where(models.DeliveryOrder.status == "created")
    ).scalars().all()
    if open_orders:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "candidates already have an unshipped order: "
            + ", ".join(o.candidate_no for o in open_orders),
        )

    created: list[models.DeliveryOrder] = []
    for candidate_no in payload.candidate_nos:
        sheet = by_no[candidate_no]
        order_no = next_order_no(db)
        order = models.DeliveryOrder(
            order_no=order_no,
            sheet_id=sheet.id,
            candidate_no=candidate_no,
            total_score=sheet_total(db, sheet),
            status="created",
        )
        db.add(order)
        db.flush()
        created.append(order)
    db.commit()
    # Re-load the aggregates in one consistent statement for the response.
    return [_order_out(_get_order_or_404(db, o.order_no)) for o in created]


@router.get("", response_model=list[schemas.DeliveryOrderOut])
def list_orders(db: Session = Depends(get_db)):
    orders = db.execute(
        _order_stmt().order_by(models.DeliveryOrder.id)
    ).scalars().unique().all()
    return [_order_out(o) for o in orders]


@router.get("/{order_no}", response_model=schemas.DeliveryOrderOut)
def get_order(order_no: str, db: Session = Depends(get_db)):
    return _order_out(_get_order_or_404(db, order_no))


@router.post(
    "/{order_no}/shipments",
    response_model=schemas.DeliveryOrderOut,
    status_code=201,
)
def register_shipment(
    order_no: str,
    payload: schemas.ShipmentIn,
    db: Session = Depends(get_db),
):
    """Register that the parcel tied to an order actually went out.

    ``shipped_at`` is the real mailing time. Reports may arrive out of order;
    batch numbers are re-derived from ``shipped_at`` after every registration
    inside the same transaction.
    """
    order = db.execute(
        select(models.DeliveryOrder).where(models.DeliveryOrder.order_no == order_no)
    ).scalar_one_or_none()
    if order is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"order {order_no!r} not found")
    existing = db.execute(
        select(models.Shipment).where(models.Shipment.delivery_order_id == order.id)
    ).scalar_one_or_none()
    if existing is not None:
        raise HTTPException(
            status.HTTP_409_CONFLICT, f"order {order_no!r} already has a shipment registered"
        )

    shipped_at = to_naive_utc(payload.shipped_at) if payload.shipped_at else utcnow()

    shipment = models.Shipment(
        delivery_order_id=order.id,
        shipped_at=shipped_at,
        score_at_ship=order.total_score,
    )
    order.status = "shipped"
    db.add(shipment)
    db.flush()
    resequence_batches(db)
    db.commit()
    # Return the committed aggregate re-read in a single statement, so the
    # response carries the final batch numbers (including any renumbering)
    # and a status derived from the same shipment set.
    return _order_out(_get_order_or_404(db, order_no))
