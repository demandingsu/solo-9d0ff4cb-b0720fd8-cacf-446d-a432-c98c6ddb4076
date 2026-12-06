from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from .db import utcnow


class Base(DeclarativeBase):
    pass


class PaperType(Base):
    __tablename__ = "paper_types"

    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(128))

    questions: Mapped[list["Question"]] = relationship(
        back_populates="paper_type",
        cascade="all, delete-orphan",
        order_by="Question.number",
    )
    answer_sheets: Mapped[list["AnswerSheet"]] = relationship(
        back_populates="paper_type",
    )


class Question(Base):
    __tablename__ = "questions"
    __table_args__ = (
        UniqueConstraint("paper_type_id", "number", name="uq_question_number"),
        CheckConstraint("score >= 0", name="ck_question_score_nonneg"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    paper_type_id: Mapped[int] = mapped_column(
        ForeignKey("paper_types.id", ondelete="CASCADE"), index=True
    )
    number: Mapped[int] = mapped_column(Integer)
    score: Mapped[int] = mapped_column(Integer)
    correct_answer: Mapped[str] = mapped_column(String(8))

    paper_type: Mapped[PaperType] = relationship(back_populates="questions")
    answers: Mapped[list["Answer"]] = relationship(back_populates="question")


class AnswerSheet(Base):
    __tablename__ = "answer_sheets"

    id: Mapped[int] = mapped_column(primary_key=True)
    paper_type_id: Mapped[int] = mapped_column(ForeignKey("paper_types.id"), index=True)
    candidate_no: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    paper_type: Mapped[PaperType] = relationship(back_populates="answer_sheets")
    answers: Mapped[list["Answer"]] = relationship(
        back_populates="sheet", cascade="all, delete-orphan"
    )
    orders: Mapped[list["DeliveryOrder"]] = relationship(
        back_populates="sheet",
        order_by="DeliveryOrder.id",
    )


class Answer(Base):
    __tablename__ = "answers"
    __table_args__ = (UniqueConstraint("sheet_id", "question_id", name="uq_answer"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    sheet_id: Mapped[int] = mapped_column(
        ForeignKey("answer_sheets.id", ondelete="CASCADE"), index=True
    )
    question_id: Mapped[int] = mapped_column(ForeignKey("questions.id"), index=True)
    response: Mapped[str] = mapped_column(String(8))

    sheet: Mapped[AnswerSheet] = relationship(back_populates="answers")
    question: Mapped[Question] = relationship(back_populates="answers")


class DeliveryOrder(Base):
    __tablename__ = "delivery_orders"

    id: Mapped[int] = mapped_column(primary_key=True)
    order_no: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    sheet_id: Mapped[int] = mapped_column(ForeignKey("answer_sheets.id"), index=True)
    candidate_no: Mapped[str] = mapped_column(String(64), index=True)
    # Snapshot of the candidate's total when the order was issued.
    total_score: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(16), default="created")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    sheet: Mapped[AnswerSheet] = relationship(back_populates="orders")
    shipments: Mapped[list["Shipment"]] = relationship(
        back_populates="order", order_by="Shipment.id"
    )


class Shipment(Base):
    __tablename__ = "shipments"

    id: Mapped[int] = mapped_column(primary_key=True)
    delivery_order_id: Mapped[int] = mapped_column(
        ForeignKey("delivery_orders.id"), unique=True, index=True
    )
    # Actual mailing time supplied by the reporter; batch numbers follow this,
    # not the order in which reports happen to arrive.
    shipped_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    # Score that was actually mailed = the order's snapshot at issue time.
    score_at_ship: Mapped[int] = mapped_column(Integer)
    batch_no: Mapped[str | None] = mapped_column(String(32), unique=True, nullable=True)
    registered_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    order: Mapped[DeliveryOrder] = relationship(back_populates="shipments")
