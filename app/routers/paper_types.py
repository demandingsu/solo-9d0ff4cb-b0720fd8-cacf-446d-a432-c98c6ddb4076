from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import models, schemas
from ..db import get_db
from ..validation import normalize_answer

router = APIRouter(prefix="/paper-types", tags=["paper types"])


def _get_type(db: Session, code: str) -> models.PaperType:
    paper_type = db.execute(
        select(models.PaperType).where(models.PaperType.code == code)
    ).scalar_one_or_none()
    if paper_type is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"paper type {code!r} not found")
    return paper_type


@router.post("", response_model=schemas.PaperTypeOut, status_code=201)
def create_paper_type(payload: schemas.PaperTypeCreate, db: Session = Depends(get_db)):
    exists = db.execute(
        select(models.PaperType).where(models.PaperType.code == payload.code)
    ).scalar_one_or_none()
    if exists is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, f"paper type {payload.code!r} already exists")
    paper_type = models.PaperType(code=payload.code, name=payload.name)
    db.add(paper_type)
    db.commit()
    db.refresh(paper_type)
    return paper_type


@router.get("", response_model=list[schemas.PaperTypeOut])
def list_paper_types(db: Session = Depends(get_db)):
    return db.execute(select(models.PaperType).order_by(models.PaperType.code)).scalars().all()


@router.get("/{code}/questions", response_model=list[schemas.QuestionOut])
def list_questions(code: str, db: Session = Depends(get_db)):
    paper_type = _get_type(db, code)
    return paper_type.questions


@router.put("/{code}/questions", response_model=list[schemas.QuestionOut], status_code=201)
def upsert_questions(
    code: str, payload: list[schemas.QuestionIn], db: Session = Depends(get_db)
):
    """Enter marks and keys for a paper type (idempotent per question number)."""
    paper_type = _get_type(db, code)
    if not payload:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "no questions supplied")
    numbers = [q.number for q in payload]
    if len(numbers) != len(set(numbers)):
        raise HTTPException(status.HTTP_409_CONFLICT, "duplicate question numbers in payload")

    existing = {
        q.number: q
        for q in db.execute(
            select(models.Question).where(models.Question.paper_type_id == paper_type.id)
        ).scalars()
    }
    for item in payload:
        answer = normalize_answer(item.correct_answer)
        question = existing.get(item.number)
        if question is None:
            question = models.Question(
                paper_type_id=paper_type.id,
                number=item.number,
                score=item.score,
                correct_answer=answer,
            )
            db.add(question)
        else:
            question.score = item.score
            question.correct_answer = answer
    db.commit()
    return _get_type(db, code).questions


@router.patch("/{code}/questions/{number}", response_model=schemas.QuestionOut)
def correct_question(
    code: str,
    number: int,
    payload: schemas.QuestionPatch,
    db: Session = Depends(get_db),
):
    """Correct the key (and optionally the marks) for one question."""
    paper_type = _get_type(db, code)
    question = db.execute(
        select(models.Question).where(
            models.Question.paper_type_id == paper_type.id,
            models.Question.number == number,
        )
    ).scalar_one_or_none()
    if question is None:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND, f"question {number} not found in paper type {code!r}"
        )
    changes = payload.model_dump(exclude_unset=True, exclude_none=True)
    if not changes:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "nothing to update")
    if "correct_answer" in changes:
        question.correct_answer = normalize_answer(changes["correct_answer"])
    if "score" in changes:
        question.score = changes["score"]
    db.commit()
    db.refresh(question)
    return question
