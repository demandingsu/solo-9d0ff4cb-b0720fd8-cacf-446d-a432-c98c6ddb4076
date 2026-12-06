from __future__ import annotations

import os
from datetime import datetime, timezone, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")


@pytest.fixture()
def client(tmp_path: Path, monkeypatch):
    """Isolated app instance backed by a fresh SQLite file per test."""
    db_url = f"sqlite:///{tmp_path / 'test.db'}"
    monkeypatch.setenv("DATABASE_URL", db_url)

    import importlib

    import app.db

    importlib.reload(app.db)
    import app.models
    importlib.reload(app.models)
    import app.services
    importlib.reload(app.services)
    import app.validation
    importlib.reload(app.validation)
    import app.schemas
    importlib.reload(app.schemas)
    import app.routers.paper_types
    importlib.reload(app.routers.paper_types)
    import app.routers.answer_sheets
    importlib.reload(app.routers.answer_sheets)
    import app.routers.delivery_orders
    importlib.reload(app.routers.delivery_orders)
    import app.routers.supplement
    importlib.reload(app.routers.supplement)
    import app.main
    importlib.reload(app.main)

    with TestClient(app.main.app) as test_client:
        assert test_client.get("/health").json()["status"] == "ok"
        yield test_client

    app.db.engine.dispose()


def seed_basic(client) -> None:
    """Paper A: 3 questions, 10 marks each. Keys A, B, C."""
    client.post("/paper-types", json={"code": "A", "name": "A 卷"})
    client.put(
        "/paper-types/A/questions",
        json=[
            {"number": 1, "score": 10, "correct_answer": "A"},
            {"number": 2, "score": 10, "correct_answer": "B"},
            {"number": 3, "score": 10, "correct_answer": "C"},
        ],
    )
    client.post(
        "/answer-sheets",
        json={
            "paper_type": "A",
            "candidate_no": "S001",
            "name": "张三",
            "answers": [
                {"number": 1, "response": "A"},
                {"number": 2, "response": "A"},
                {"number": 3, "response": "C"},
            ],
        },
    )
    client.post(
        "/answer-sheets",
        json={
            "paper_type": "A",
            "candidate_no": "S002",
            "name": "李四",
            "answers": [
                {"number": 1, "response": "B"},
                {"number": 2, "response": "B"},
                {"number": 3, "response": "D"},
            ],
        },
    )
    client.post(
        "/answer-sheets",
        json={
            "paper_type": "A",
            "candidate_no": "S003",
            "name": "王五",
            "answers": [
                {"number": 1, "response": "A"},
                {"number": 2, "response": "B"},
                {"number": 3, "response": "C"},
            ],
        },
    )


def iso(dt: datetime) -> str:
    return dt.replace(tzinfo=timezone.utc).isoformat()


def test_create_and_score(client):
    seed_basic(client)
    sheet = client.get("/answer-sheets/S001").json()
    assert sheet["total_score"] == 20  # Q1 + Q3
    assert [a["awarded"] for a in sheet["answers"]] == [10, 0, 10]


def test_key_correction_updates_scores(client):
    seed_basic(client)
    assert client.get("/answer-sheets/S002").json()["total_score"] == 10
    r = client.patch("/paper-types/A/questions/1", json={"correct_answer": "B"})
    assert r.status_code == 200
    assert client.get("/answer-sheets/S001").json()["total_score"] == 10  # 10 + 10
    assert client.get("/answer-sheets/S002").json()["total_score"] == 20  # 10 + 10


def test_order_snapshot_frozen_after_correction(client):
    seed_basic(client)
    created = client.post("/delivery-orders", json={"candidate_nos": ["S001", "S002"]}).json()
    assert len(created) == 2
    snap = {o["candidate_no"]: o["total_score"] for o in created}
    assert snap == {"S001": 20, "S002": 10}

    client.patch("/paper-types/A/questions/2", json={"correct_answer": "A"})
    list_orders = client.get("/delivery-orders").json()
    assert {o["candidate_no"]: o["total_score"] for o in list_orders} == snap
    assert client.get("/answer-sheets/S001").json()["total_score"] == 30
    # S002 answered B/B/D: Q1 0, Q2 10, Q3 0 -> 10 before; after key Q2 -> A: 0.
    assert client.get("/answer-sheets/S002").json()["total_score"] == 0


def test_out_of_order_shipments_get_ordered_batch_numbers(client):
    seed_basic(client)
    created = client.post("/delivery-orders", json={"candidate_nos": ["S001", "S002", "S003"]}).json()
    by_c = {o["candidate_no"]: o["order_no"] for o in created}

    base = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
    # Reported in a scrambled order but mailed at 09:00, 10:00, 11:00.
    reports = [
        ("S003", base + timedelta(hours=2)),
        ("S001", base + timedelta(hours=0)),
        ("S002", base + timedelta(hours=1)),
    ]
    for cand, shipped_at in reports:
        r = client.post(
            f"/delivery-orders/{by_c[cand]}/shipments",
            json={"shipped_at": iso(shipped_at)},
        )
        assert r.status_code == 201, r.text

    orders = {o["candidate_no"]: o for o in client.get("/delivery-orders").json()}
    assert orders["S001"]["shipments"][0]["batch_no"] == "B0001"
    assert orders["S002"]["shipments"][0]["batch_no"] == "B0002"
    assert orders["S003"]["shipments"][0]["batch_no"] == "B0003"

    # A new report arriving late but mailed earliest must shift the others.
    r = client.post(
        "/delivery-orders",
        json={"candidate_nos": ["S002"]},
    )
    # S002 already shipped, so a new order is allowed (previous status shipped).
    assert r.status_code == 201
    new_order = [o for o in r.json() if o["candidate_no"] == "S002"][0]["order_no"]
    r = client.post(
        f"/delivery-orders/{new_order}/shipments",
        json={"shipped_at": iso(base - timedelta(hours=1))},
    )
    assert r.status_code == 201, r.text
    assert r.json()["shipments"][0]["batch_no"] == "B0001"
    orders = {o["candidate_no"]: o for o in client.get("/delivery-orders").json()}
    # Oldest order now has two shipments; latest one is B0001.
    assert orders["S002"]["shipments"][-1]["batch_no"] == "B0001"
    assert orders["S001"]["shipments"][0]["batch_no"] == "B0002"
    assert orders["S003"]["shipments"][0]["batch_no"] == "B0004"


def test_supplement_list_only_mismatched_and_shipped(client):
    seed_basic(client)
    client.post("/delivery-orders", json={"candidate_nos": ["S001", "S002"]})
    client.post(
        "/delivery-orders/D0001/shipments",
        json={"shipped_at": iso(datetime(2026, 12, 1, 9, tzinfo=timezone.utc))},
    )
    client.post(
        "/delivery-orders/D0002/shipments",
        json={"shipped_at": iso(datetime(2026, 12, 1, 10, tzinfo=timezone.utc))},
    )
    # S003 has no order at all -> never listed.
    client.patch("/paper-types/A/questions/2", json={"correct_answer": "A"})
    # S001: 20 -> 30 (listed). S002: 10 -> 20 (listed).
    entries = {e["candidate_no"]: e for e in client.get("/supplement-list").json()}
    assert set(entries) == {"S001", "S002"}
    assert entries["S001"]["latest_total"] == 30
    assert entries["S001"]["last_shipped_score"] == 20
    # S002 answered B/B/D: only Q2 was right, and its key changed to A -> 0.
    assert entries["S002"]["latest_total"] == 0
    assert entries["S002"]["last_shipped_score"] == 10

    # S003 mail it, with a score matching current total -> not listed.
    order = client.post("/delivery-orders", json={"candidate_nos": ["S003"]}).json()[0]
    client.post(
        f"/delivery-orders/{order['order_no']}/shipments",
        json={"shipped_at": iso(datetime(2026, 12, 1, 11, tzinfo=timezone.utc))},
    )
    entries = {e["candidate_no"]: e for e in client.get("/supplement-list").json()}
    assert "S003" not in entries


def test_repeated_corrections_and_late_reports(client):
    """Continuous corrections without duplication, then late report rounds."""
    seed_basic(client)
    client.post("/delivery-orders", json={"candidate_nos": ["S001"]})
    client.post(
        "/delivery-orders/D0001/shipments",
        json={"shipped_at": iso(datetime(2026, 12, 1, 9, tzinfo=timezone.utc))},
    )
    # First correction: Q2 B -> A; S001 (A A C) now 30.
    client.patch("/paper-types/A/questions/2", json={"correct_answer": "A"})
    e1 = client.get("/supplement-list").json()
    assert e1[0]["latest_total"] == 30 and e1[0]["last_shipped_score"] == 20

    # Second correction: Q3 C -> D; S001 (A A C) drops to 20 == mailed score,
    # so it drops off the list (not a "different score" any more).
    client.patch("/paper-types/A/questions/3", json={"correct_answer": "D"})
    assert client.get("/supplement-list").json() == []

    # Third correction fixes it back: S001 30 again.
    client.patch("/paper-types/A/questions/3", json={"correct_answer": "C"})
    e3 = client.get("/supplement-list").json()
    assert e3[0]["latest_total"] == 30

    # Late report for a second round of mailing; reported with an earlier actual time.
    # Redelivery round: mail the corrected score, report it late.
    order = client.post("/delivery-orders", json={"candidate_nos": ["S001"]}).json()[0]
    assert order["total_score"] == 30
    # Still listed before the new parcel goes out: only mailed score on record is 20.
    assert client.get("/supplement-list").json()[0]["latest_total"] == 30
    r = client.post(
        f"/delivery-orders/{order['order_no']}/shipments",
        json={"shipped_at": iso(datetime(2026, 12, 2, 8, tzinfo=timezone.utc))},
    )
    assert r.status_code == 201
    assert r.json()["shipments"][0]["batch_no"] == "B0002"
    first = [o for o in client.get("/delivery-orders").json() if o["order_no"] == "D0001"][0]
    assert first["shipments"][0]["batch_no"] == "B0001"
    assert client.get("/supplement-list").json() == []


def test_validation_errors(client):
    seed_basic(client)
    assert client.post("/paper-types", json={"code": "A", "name": "dup"}).status_code == 409
    assert client.post("/answer-sheets", json={
        "paper_type": "Z", "candidate_no": "X", "name": "x",
        "answers": [{"number": 1, "response": "A"}],
    }).status_code == 404
    assert client.post("/answer-sheets", json={
        "paper_type": "A", "candidate_no": "S001", "name": "x",
        "answers": [{"number": 1, "response": "A"}],
    }).status_code == 409
    assert client.post("/delivery-orders", json={"candidate_nos": ["NOPE"]}).status_code == 422
    assert client.post("/delivery-orders/D9999/shipments", json={}).status_code == 404

    # Duplicate open order (this also creates D0001).
    assert client.post("/delivery-orders", json={"candidate_nos": ["S001"]}).status_code == 201
    assert client.post("/delivery-orders", json={"candidate_nos": ["S001"]}).status_code == 409
    # Double shipment on the same order.
    client.post("/delivery-orders/D0001/shipments", json={})
    assert client.post("/delivery-orders/D0001/shipments", json={}).status_code == 409
    # Once shipped, a fresh redelivery order is allowed.
    assert client.post("/delivery-orders", json={"candidate_nos": ["S001"]}).status_code == 201
