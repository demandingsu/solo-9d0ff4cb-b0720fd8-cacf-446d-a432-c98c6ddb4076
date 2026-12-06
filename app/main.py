from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI
from sqlalchemy import inspect

from .db import engine
from .models import Base
from .routers import answer_sheets, delivery_orders, paper_types, supplement

@asynccontextmanager
async def lifespan(app: FastAPI):
    Base.metadata.create_all(engine)
    yield


app = FastAPI(
    title="Score Redelivery API",
    summary="Recompute competition scores after key corrections and track redelivery.",
    version="0.1.0",
    lifespan=lifespan,
)

app.include_router(paper_types.router)
app.include_router(answer_sheets.router)
app.include_router(delivery_orders.router)
app.include_router(supplement.router)


@app.get("/health", tags=["ops"])
def health():
    return {"status": "ok", "tables": inspect(engine).get_table_names()}
