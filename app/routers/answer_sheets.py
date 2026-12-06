from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import models, schemas
from ..db import get_db
from ..services import sheet_total
from ..validation import normalize_answer

router = APIRouter(prefix="/answer-sheets", tags=["answer sheets"])


def _sheet_out(db: Session, sheet: models.AnswerSheet) -> schemas.AnswerSheetOut:
    return schemas.AnswerSheetOut(
        id=sheet.id,
        candidate_no=sheet.candidate_no,
        name=sheet.name,
        paper_type=sheet.paper_type.code,
        total_score=sheet_total(db, sheet),
        answers=[
            {
                "number": a.question.number,
                "response": a.response,
                "correct_answer": a.question.correct_answer,
                "score": a.question.score,
                "awarded": a.question.score if a.response == a.question.correct_answer else 0,
            }
            for a in sorted(sheet.answers, key=lambda a: a.question.number)
        ],
    )


@router.post("", response_model=schemas.AnswerSheetOut, status_code=201)
def create_sheet(payload: schemas.AnswerSheetCreate, db: Session = Depends(get_db)):
    paper_type = db.execute(
        select(models.PaperType).where(models.PaperType.code == payload.paper_type)
    ).scalar_one_or_none()
    if paper_type is None:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND, f"paper type {payload.paper_type!r} not found"
        )
    if db.execute(
        select(models.AnswerSheet).where(
            models.AnswerSheet.candidate_no == payload.candidate_no
        )
    ).scalar_one_or_none() is not None:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"answer sheet for candidate {payload.candidate_no!r} already exists",
        )

    questions = {
        q.number: q for q in paper_type.questions
    }
    if not questions:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            f"paper type {payload.paper_type!r} has no questions",
        )
    seen: set[int] = set()
    sheet = models.AnswerSheet(
        paper_type_id=paper_type.id,
        candidate_no=payload.candidate_no,
        name=payload.name,
    )
    db.add(sheet)
    db.flush()
    for item in payload.answers:
        if item.number not in questions:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                f"question {item.number} does not belong to paper type {payload.paper_type!r}",
            )
        if item.number in seen:
            raise HTTPException(
                status.HTTP_409_CONFLICT, f"duplicate answer for question {item.number}"
            )
        seen.add(item.number)
        db.add(
            models.Answer(
                sheet_id=sheet.id,
                question_id=questions[item.number].id,
                response=normalize_answer(item.response),
            )
        )
    db.commit()
    db.refresh(sheet)
    return _sheet_out(db, sheet)


@router.get("/{candidate_no}", response_model=schemas.AnswerSheetOut)
def get_sheet(candidate_no: str, db: Session = Depends(get_db)):
    sheet = db.execute(
        select(models.AnswerSheet).where(models.AnswerSheet.candidate_no == candidate_no)
    ).scalar_one_or_none()
    if sheet is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"candidate {candidate_no!r} not found")
    return _sheet_out(db, sheet)
