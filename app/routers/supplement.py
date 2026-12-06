from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .. import models, schemas
from ..db import get_db

router = APIRouter(tags=["supplement list"])

# Current live total of an answer sheet, computed from the *current* answer
# keys and question scores. This is the same rule as services.sheet_total but
# expressed as a correlated scalar subquery so it can be read in the SAME
# statement (and therefore the SAME committed snapshot) as the shipment rows.
_current_total = (
    select(func.coalesce(func.sum(models.Question.score), 0))
    .select_from(models.Answer)
    .join(models.Question, models.Answer.question_id == models.Question.id)
    .where(models.Answer.sheet_id == models.AnswerSheet.id)
    .where(models.Answer.response == models.Question.correct_answer)
    .correlate(models.AnswerSheet)
    .scalar_subquery()
)


@router.get("/supplement-list", response_model=list[schemas.SupplementEntry])
def supplement_list(
    paper_type: str | None = Query(default=None),
    db: Session = Depends(get_db),
):
    """Candidates with at least one mailing whose current total differs from
    the score of their most recent actual mailing (across all their orders).

    The whole response is built from one SELECT: shipment, its order, the
    candidate's sheet/paper type and the live total are all read from the
    same committed state. "Most recent mailing" is the shipment with the
    greatest (``shipped_at``, ``id``) -- i.e. the last parcel by actual
    mailing time, independent of report arrival order. The returned
    ``order_no`` / ``last_shipped_at`` / ``last_batch_no`` /
    ``last_shipped_score`` all belong to that exact shipment.
    """
    stmt = (
        select(
            models.Shipment,
            models.DeliveryOrder,
            models.AnswerSheet,
            models.PaperType,
            _current_total.label("current_total"),
        )
        .join(
            models.DeliveryOrder,
            models.Shipment.delivery_order_id == models.DeliveryOrder.id,
        )
        .join(models.AnswerSheet, models.DeliveryOrder.sheet_id == models.AnswerSheet.id)
        .join(models.PaperType, models.AnswerSheet.paper_type_id == models.PaperType.id)
    )
    if paper_type is not None:
        stmt = stmt.where(models.PaperType.code == paper_type)
    # Ascending order + last-wins per candidate == latest by (shipped_at, id).
    stmt = stmt.order_by(models.Shipment.shipped_at, models.Shipment.id)

    latest_by_candidate: dict[str, tuple] = {}
    for shipment, order, sheet, ptype, current_total in db.execute(stmt).all():
        latest_by_candidate[sheet.candidate_no] = (
            shipment,
            order,
            sheet,
            ptype,
            int(current_total),
        )

    entries: list[schemas.SupplementEntry] = []
    for candidate_no in sorted(latest_by_candidate):
        shipment, order, sheet, ptype, latest_total = latest_by_candidate[candidate_no]
        # Only candidates whose live total differs from the score actually
        # mailed on the last shipment. Equal scores leave the list.
        if latest_total == shipment.score_at_ship:
            continue
        entries.append(
            schemas.SupplementEntry(
                candidate_no=candidate_no,
                name=sheet.name,
                paper_type=ptype.code,
                order_no=order.order_no,
                latest_total=latest_total,
                last_shipped_score=shipment.score_at_ship,
                last_shipped_at=shipment.shipped_at,
                last_batch_no=shipment.batch_no,
            )
        )
    return entries
