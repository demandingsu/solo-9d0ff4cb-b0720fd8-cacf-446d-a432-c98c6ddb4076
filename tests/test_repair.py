"""Regression tests for the delivery-order / supplement-list consistency fix.

Covers the reported incident family:

* an order that already has a real shipment batch must never be returned with
  status ``created`` (待寄) -- in list or detail;
* one list/detail response must carry batch numbers that all belong to the
  same global (shipped_at, id) ordering;
* the supplement row's order_no / shipped_at / batch_no / shipped score must
  all identify the candidate's last *actual* shipment, while latest_total is
  recomputed from the current keys;
* reads concurrent with shipment registration, out-of-order late reports and
  key corrections must never assemble a response from mixed committed states.
"""
from __future__ import annotations

import random
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def repair_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Isolated app instance backed by a fresh SQLite file per test."""
    db_url = f"sqlite:///{tmp_path / 'repair.db'}"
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


def iso(dt: datetime) -> str:
    return dt.replace(tzinfo=timezone.utc).isoformat()


def parse_ts(value: str) -> datetime:
    return (
        datetime.fromisoformat(value.replace("Z", "+00:00"))
        .astimezone(timezone.utc)
        .replace(tzinfo=None)
    )


def seed_paper_and_sheets(client: TestClient, code: str, candidates: list[tuple[str, str]]):
    """Create a 3-question paper (10 marks each, keys A/B/C) and sheets.

    ``candidates`` maps candidate_no -> name; every sheet answers ABC and is
    therefore worth 30 under the initial keys.
    """
    assert client.post("/paper-types", json={"code": code, "name": f"{code} 卷"}).status_code == 201
    r = client.put(
        f"/paper-types/{code}/questions",
        json=[
            {"number": 1, "score": 10, "correct_answer": "A"},
            {"number": 2, "score": 10, "correct_answer": "B"},
            {"number": 3, "score": 10, "correct_answer": "C"},
        ],
    )
    assert r.status_code == 201, r.text
    for candidate_no, name in candidates:
        r = client.post(
            "/answer-sheets",
            json={
                "paper_type": code,
                "candidate_no": candidate_no,
                "name": name,
                "answers": [
                    {"number": 1, "response": "A"},
                    {"number": 2, "response": "B"},
                    {"number": 3, "response": "C"},
                ],
            },
        )
        assert r.status_code == 201, r.text


def validate_order_aggregate(payload: list[dict]) -> list[str]:
    """Return a list of invariant violations for a /delivery-orders payload."""
    problems: list[str] = []
    all_shipments: list[dict] = []
    for order in payload:
        shipments = order.get("shipments") or []
        expected_status = "shipped" if shipments else "created"
        if order.get("status") != expected_status:
            problems.append(
                f"order {order.get('order_no')} status={order.get('status')!r} "
                f"but shipments={[(s.get('batch_no')) for s in shipments]}"
            )
        for shipment in shipments:
            if not shipment.get("batch_no"):
                problems.append(
                    f"order {order.get('order_no')} shipment {shipment.get('id')} has no batch_no"
                )
            all_shipments.append(shipment)

    ranked = sorted(all_shipments, key=lambda s: (parse_ts(s["shipped_at"]), s["id"]))
    for rank, shipment in enumerate(ranked, start=1):
        expected_batch = f"B{rank:04d}"
        if shipment.get("batch_no") != expected_batch:
            problems.append(
                f"batch rank mixed in one response: shipment {shipment.get('id')} "
                f"at {shipment.get('shipped_at')} got {shipment.get('batch_no')!r} "
                f"but rank {rank} expects {expected_batch!r}; "
                f"response set={[(s['id'], s.get('batch_no')) for s in ranked]}"
            )
            break
    return problems


def test_list_and_detail_status_and_batch_consistency(repair_client: TestClient):
    client = repair_client
    seed_paper_and_sheets(client, "A", [("S1", "甲"), ("S2", "乙"), ("S3", "丙")])

    created = client.post("/delivery-orders", json={"candidate_nos": ["S1", "S2", "S3"]}).json()
    by_candidate = {o["candidate_no"]: o["order_no"] for o in created}
    assert [o["status"] for o in created] == ["created"] * 3

    # Before any shipment: list and detail both say 待寄 with empty details.
    listing = client.get("/delivery-orders").json()
    assert validate_order_aggregate(listing) == []
    for order_no in by_candidate.values():
        detail = client.get(f"/delivery-orders/{order_no}").json()
        assert detail["status"] == "created"
        assert detail["shipments"] == []

    base = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
    # Report in scrambled order; actual mailing times are 09:00/10:00/11:00.
    reports = [
        ("S3", base + timedelta(hours=2)),
        ("S1", base + timedelta(hours=0)),
        ("S2", base + timedelta(hours=1)),
    ]
    for candidate, shipped_at in reports:
        r = client.post(
            f"/delivery-orders/{by_candidate[candidate]}/shipments",
            json={"shipped_at": iso(shipped_at)},
        )
        assert r.status_code == 201, r.text

    listing = client.get("/delivery-orders").json()
    assert validate_order_aggregate(listing) == []
    rows = {o["order_no"]: o for o in listing}
    assert rows[by_candidate["S1"]]["status"] == "shipped"
    assert rows[by_candidate["S1"]]["shipments"][0]["batch_no"] == "B0001"
    assert rows[by_candidate["S2"]]["shipments"][0]["batch_no"] == "B0002"
    assert rows[by_candidate["S3"]]["shipments"][0]["batch_no"] == "B0003"

    # Detail must agree with the list row, status included.
    for candidate in ("S1", "S2", "S3"):
        order_no = by_candidate[candidate]
        detail = client.get(f"/delivery-orders/{order_no}").json()
        assert detail["status"] == "shipped"
        assert detail["shipments"] == rows[order_no]["shipments"]

    # Late redelivery for S2 with an actual time EARLIER than every batch:
    # global renumbering shifts the old batches; the new order takes B0001.
    new_order = client.post("/delivery-orders", json={"candidate_nos": ["S2"]}).json()[0]
    assert new_order["order_no"] == "D0004"
    r = client.post(
        "/delivery-orders/D0004/shipments",
        json={"shipped_at": iso(base - timedelta(hours=1))},
    )
    assert r.status_code == 201, r.text
    assert r.json()["status"] == "shipped"
    assert r.json()["shipments"][0]["batch_no"] == "B0001"

    listing = client.get("/delivery-orders").json()
    assert validate_order_aggregate(listing) == []
    rows = {o["order_no"]: o for o in listing}
    assert rows["D0004"]["shipments"][0]["batch_no"] == "B0001"
    assert rows["D0001"]["shipments"][0]["batch_no"] == "B0002"
    assert rows["D0002"]["shipments"][0]["batch_no"] == "B0003"
    assert rows["D0003"]["shipments"][0]["batch_no"] == "B0004"
    for order_no, batch in [("D0004", "B0001"), ("D0001", "B0002"), ("D0002", "B0003"), ("D0003", "B0004")]:
        detail = client.get(f"/delivery-orders/{order_no}").json()
        assert detail["status"] == "shipped"
        assert detail["shipments"][0]["batch_no"] == batch


def test_supplement_row_pairs_new_score_with_last_actual_shipment(repair_client: TestClient):
    client = repair_client
    # Two questions, 10 marks each. C1 answers A / A -> initial total 10.
    assert client.post("/paper-types", json={"code": "T", "name": "T 卷"}).status_code == 201
    client.put(
        "/paper-types/T/questions",
        json=[
            {"number": 1, "score": 10, "correct_answer": "A"},
            {"number": 2, "score": 10, "correct_answer": "B"},
        ],
    )
    assert client.post(
        "/answer-sheets",
        json={
            "paper_type": "T",
            "candidate_no": "C1",
            "name": "考生C1",
            "answers": [
                {"number": 1, "response": "A"},
                {"number": 2, "response": "A"},
            ],
        },
    ).status_code == 201

    t_old = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
    t_new = datetime(2026, 12, 2, 9, 0, tzinfo=timezone.utc)

    # First order snapshots 10; first (older) actual shipment scores 10.
    o1 = client.post("/delivery-orders", json={"candidate_nos": ["C1"]}).json()[0]
    assert o1["order_no"] == "D0001" and o1["total_score"] == 10
    r = client.post("/delivery-orders/D0001/shipments", json={"shipped_at": iso(t_old)})
    assert r.status_code == 201, r.text
    assert r.json()["shipments"][0]["batch_no"] == "B0001"

    # Correction Q2 B -> A: C1's live total becomes 20.
    assert client.patch("/paper-types/T/questions/2", json={"correct_answer": "A"}).status_code == 200

    # Redelivery order snapshots the corrected 20; its shipment is the LAST
    # actual mailing (t_new > t_old) and carries B0002 after renumbering.
    o2 = client.post("/delivery-orders", json={"candidate_nos": ["C1"]}).json()[0]
    assert o2["order_no"] == "D0002" and o2["total_score"] == 20
    r = client.post("/delivery-orders/D0002/shipments", json={"shipped_at": iso(t_new)})
    assert r.status_code == 201, r.text
    assert r.json()["shipments"][0]["batch_no"] == "B0002"
    # Old batch was renumbered to B0001.
    assert client.get("/delivery-orders/D0001").json()["shipments"][0]["batch_no"] == "B0001"

    # Another correction changes the live total back to 10 -- equal to the
    # OLD shipment's score but DIFFERENT from the LAST shipment's score (20).
    assert client.patch("/paper-types/T/questions/1", json={"correct_answer": "B"}).status_code == 200
    assert client.get("/answer-sheets/C1").json()["total_score"] == 10

    entries = client.get("/supplement-list").json()
    assert len(entries) == 1, entries
    row = entries[0]
    # New live score paired with the LAST actual shipment's identity/fields.
    assert row["candidate_no"] == "C1"
    assert row["name"] == "考生C1"
    assert row["paper_type"] == "T"
    assert row["latest_total"] == 10
    assert row["last_shipped_score"] == 20
    assert row["order_no"] == "D0002"
    assert parse_ts(row["last_shipped_at"]) == t_new.replace(tzinfo=None)
    assert row["last_batch_no"] == "B0002"

    # Paper-type filter works on the same consistent row.
    assert client.get("/supplement-list", params={"paper_type": "T"}).json() == entries
    assert client.get("/supplement-list", params={"paper_type": "NOPE"}).json() == []

    # Correct Q1 back: live total returns to 20 == last shipped score -> leave.
    assert client.patch("/paper-types/T/questions/1", json={"correct_answer": "A"}).status_code == 200
    assert client.get("/supplement-list").json() == []


def test_concurrent_reads_during_registration_late_report_and_correction(repair_client: TestClient):
    """Threaded stress: readers validate every response while writes happen."""
    client = repair_client
    n_candidates = 12
    candidates = [(f"R{i:03d}", f"考生{i}") for i in range(n_candidates)]
    seed_paper_and_sheets(client, "R", candidates)
    order_nos = [
        o["order_no"]
        for o in client.post(
            "/delivery-orders", json={"candidate_nos": [c for c, _ in candidates]}
        ).json()
    ]
    assert len(order_nos) == n_candidates

    stop = threading.Event()
    violations: list[str] = []
    vlock = threading.Lock()
    counters = {"list": 0, "detail": 0, "supp": 0}
    clock = random.Random(7)

    def reader():
        while not stop.is_set():
            r = client.get("/delivery-orders")
            if r.status_code != 200:
                with vlock:
                    violations.append(f"list HTTP {r.status_code}: {r.text[:200]}")
                continue
            with vlock:
                counters["list"] += 1
            problems = validate_order_aggregate(r.json())
            if problems:
                with vlock:
                    violations.extend(problems[:3])
            if clock.random() < 0.25:
                ono = f"D{clock.randint(1, n_candidates + 4):04d}"
                d = client.get(f"/delivery-orders/{ono}")
                with vlock:
                    counters["detail"] += 1
                if d.status_code == 200:
                    o = d.json()
                    expected = "shipped" if o["shipments"] else "created"
                    if o["status"] != expected:
                        with vlock:
                            violations.append(
                                f"detail {ono} status={o['status']} expected={expected}"
                            )
            s = client.get("/supplement-list", params={"paper_type": "R"})
            with vlock:
                counters["supp"] += 1
            if s.status_code != 200:
                with vlock:
                    violations.append(f"supplement HTTP {s.status_code}")
            else:
                rows = s.json()
                if len({e["candidate_no"] for e in rows}) != len(rows):
                    with vlock:
                        violations.append("duplicate candidate in supplement list")
            time.sleep(0.004)

    def writer():
        base = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
        wave1 = list(enumerate(order_nos))
        random.Random(42).shuffle(wave1)
        for i, ono in wave1:
            if stop.is_set():
                return
            ts = base + timedelta(minutes=i * 7)
            r = client.post(f"/delivery-orders/{ono}/shipments", json={"shipped_at": iso(ts)})
            assert r.status_code == 201, r.text
        late = [c for c, _ in candidates[:4]]
        new_orders = [
            o["order_no"]
            for o in client.post("/delivery-orders", json={"candidate_nos": late}).json()
        ]
        random.Random(99).shuffle(new_orders)
        for j, ono in enumerate(new_orders):
            if stop.is_set():
                return
            ts = base - timedelta(hours=3) + timedelta(minutes=j * 5)
            r = client.post(f"/delivery-orders/{ono}/shipments", json={"shipped_at": iso(ts)})
            assert r.status_code == 201, r.text

    def corrector():
        flip = False
        deadline = time.time() + 7.0
        while time.time() < deadline and not stop.is_set():
            key = "A" if flip else "B"
            flip = not flip
            r = client.patch("/paper-types/R/questions/2", json={"correct_answer": key})
            assert r.status_code == 200, r.text
            time.sleep(0.02)

    readers = [threading.Thread(target=reader, daemon=True) for _ in range(4)]
    for t in readers:
        t.start()
    w = threading.Thread(target=writer, daemon=True)
    w.start()
    c = threading.Thread(target=corrector, daemon=True)
    c.start()

    time.sleep(7.0)
    stop.set()
    w.join(timeout=15)
    c.join(timeout=5)
    for t in readers:
        t.join(timeout=15)

    # Quiescent final reads must also be clean.
    final_list = client.get("/delivery-orders").json()
    violations.extend(validate_order_aggregate(final_list))
    assert client.get("/supplement-list", params={"paper_type": "R"}).status_code == 200

    assert counters["list"] >= 20, counters
    assert not violations, "consistency violations under concurrency:\n" + "\n".join(
        violations[:10]
    )
