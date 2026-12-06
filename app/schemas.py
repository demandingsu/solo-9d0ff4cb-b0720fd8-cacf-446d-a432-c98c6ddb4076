from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, PlainSerializer, field_validator
from typing_extensions import Annotated

from .db import as_utc_string, to_naive_utc

UtcTimestamp = Annotated[datetime, PlainSerializer(as_utc_string, return_type=str)]


class ORMModel(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class PaperTypeCreate(BaseModel):
    code: str = Field(min_length=1, max_length=32)
    name: str = Field(min_length=1, max_length=128)

    @field_validator("code")
    @classmethod
    def strip_code(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("code must not be blank")
        return v


class PaperTypeOut(ORMModel):
    id: int
    code: str
    name: str


class QuestionIn(BaseModel):
    number: int = Field(ge=1)
    score: int = Field(ge=0)
    correct_answer: str

    @field_validator("correct_answer")
    @classmethod
    def try_normalize(cls, v: str) -> str:
        v = v.strip().upper()
        if not v or not v.isalpha():
            raise ValueError("correct_answer must be a single letter A-Z")
        return v


class QuestionOut(ORMModel):
    id: int
    number: int
    score: int
    correct_answer: str


class QuestionPatch(BaseModel):
    correct_answer: str | None = None
    score: int | None = Field(default=None, ge=0)


class AnswerIn(BaseModel):
    number: int = Field(ge=1)
    response: str

    @field_validator("response")
    @classmethod
    def try_normalize(cls, v: str) -> str:
        v = v.strip().upper()
        if not v or not v.isalpha():
            raise ValueError("response must be a single letter A-Z")
        return v


class AnswerSheetCreate(BaseModel):
    paper_type: str
    candidate_no: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=128)
    answers: list[AnswerIn]


class AnswerLine(BaseModel):
    number: int
    response: str
    correct_answer: str
    score: int
    awarded: int


class AnswerSheetOut(ORMModel):
    id: int
    candidate_no: str
    name: str
    paper_type: str
    total_score: int
    answers: list[AnswerLine]


class DeliveryOrderCreate(BaseModel):
    candidate_nos: list[str] = Field(min_length=1)

    @field_validator("candidate_nos")
    @classmethod
    def dedupe(cls, v: list[str]) -> list[str]:
        seen: list[str] = []
        for item in v:
            item = item.strip()
            if item and item not in seen:
                seen.append(item)
        if not seen:
            raise ValueError("candidate_nos must not be empty")
        return seen


class ShipmentIn(BaseModel):
    shipped_at: datetime | None = None

    @field_validator("shipped_at")
    @classmethod
    def naive(cls, v: datetime | None) -> datetime | None:
        return to_naive_utc(v) if v is not None else None


class ShipmentOut(ORMModel):
    id: int
    shipped_at: UtcTimestamp
    score_at_ship: int
    batch_no: str | None
    registered_at: UtcTimestamp



class DeliveryOrderOut(ORMModel):
    id: int
    order_no: str
    candidate_no: str
    total_score: int
    status: str
    created_at: UtcTimestamp
    shipments: list[ShipmentOut]



class SupplementEntry(BaseModel):
    candidate_no: str
    name: str
    paper_type: str
    order_no: str
    latest_total: int
    last_shipped_score: int
    last_shipped_at: UtcTimestamp
    last_batch_no: str | None

