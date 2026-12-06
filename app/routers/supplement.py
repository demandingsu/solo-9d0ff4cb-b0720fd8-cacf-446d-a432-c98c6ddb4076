from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import models, schemas
from ..db import get_db
from ..services import sheet_total

router = APIRouter(tags=["supplement list"])


@router.get("/supplement-list", response_model=list[schemas.SupplementEntry])
def supplement_list(
    paper_type: str | None = Query(default=None),
    db: Session = Depends(get_db),
):
    """Candidates with at least one mailing whose current total differs from
    the score of their most recent mailing (across all their orders).

    Both scores are returned. Ordering does not depend on report order:
    "most recent mailing" is the latest by actual mailing time.
    """
    query = (
        select(models.Shipment, models.DeliveryOrder, models.AnswerSheet, models.PaperType)
        .join(models.DeliveryOrder, models.Shipment.delivery_order_id == models.DeliveryOrder.id)
        .join(models.AnswerSheet, models.DeliveryOrder.sheet_id == models.AnswerSheet.id)
        .join(models.PaperType, models.AnswerSheet.paper_type_id == models.PaperType.id)
    )
    if paper_type is not None:
        query = query.where(models.PaperType.code == paper_type)
    rows = db.execute(
        query.order_by(models.Shipment.shipped_at, models.Shipment.id)
    ).all()

    latest_by_candidate: dict[str, tuple] = {}
    for shipment, order, sheet, ptype in rows:
        latest_by_candidate[sheet.candidate_no] = (shipment, order, sheet, ptype)

    entries: list[schemas.SupplementEntry] = []
    for candidate_no in sorted(latest_by_candidate):
        shipment, order, sheet, ptype = latest_by_candidate[candidate_no]
        latest = sheet_total(db, sheet)
        if latest == shipment.score_at_ship:
            continue
        entries.append(
            schemas.SupplementEntry(
                candidate_no=candidate_no,
                name=sheet.name,
                paper_type=ptype.code,
                order_no=order.order_no,
                latest_total=latest,
                last_shipped_score=shipment.score_at_ship,
                last_shipped_at=shipment.shipped_at,
                last_batch_no=shipment.batch_no,
            )
        )
    return entries
