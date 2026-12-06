"""Pure scoring helpers shared by the API and tests."""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import models


def sheet_total(db: Session, sheet: models.AnswerSheet) -> int:
    """Recompute a sheet's total from current question keys and marks."""
    rows = db.execute(
        select(models.Answer.response, models.Question.score, models.Question.correct_answer)
        .join(models.Question, models.Answer.question_id == models.Question.id)
        .where(models.Answer.sheet_id == sheet.id)
    ).all()
    return sum(
        score for response, score, correct in rows if response == correct
    )


def next_order_no(db: Session) -> str:
    last = db.execute(
        select(models.DeliveryOrder.order_no)
        .order_by(models.DeliveryOrder.id.desc())
        .limit(1)
    ).scalar_one_or_none()
    seq = 1
    if last and last.startswith("D") and last[1:].isdigit():
        seq = int(last[1:]) + 1
    return f"D{seq:04d}"


def resequence_batches(db: Session) -> None:
    """Assign batch numbers by actual mailing time (ties broken by report id).

    Batch numbers are recomputed after every registration so that out-of-order
    reports still end up with numbers reflecting when parcels actually left.
    """
    shipments = db.execute(
        select(models.Shipment).order_by(models.Shipment.shipped_at, models.Shipment.id)
    ).scalars().all()
    # Clear first: batch_no is unique, so ranks cannot be swapped in place.
    for shipment in shipments:
        shipment.batch_no = None
    db.flush()
    for rank, shipment in enumerate(shipments, start=1):
        shipment.batch_no = f"B{rank:04d}"
    db.flush()


def last_shipment(db: Session, order_id: int) -> models.Shipment | None:
    return db.execute(
        select(models.Shipment)
        .where(models.Shipment.delivery_order_id == order_id)
        .order_by(models.Shipment.shipped_at.desc(), models.Shipment.id.desc())
        .limit(1)
    ).scalar_one_or_none()
