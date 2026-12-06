#!/usr/bin/env python3
"""Consistency race checker for the score-redelivery API.

Hammers the three repaired read endpoints while a writer registers shipments
(out-of-order reports plus early-timed late reports that renumber batches)
and a corrector toggles answer keys. Every response is checked against the
task invariants:

  * ``status`` is ``shipped`` iff the order carries shipment details;
  * the batch numbers inside one /delivery-orders response match the global
    rank order by (shipped_at, id) of the shipments carried in that same
    response (i.e. the response is one committed aggregate, not a mix of
    states read at different times);
  * /supplement-list stays well-formed and never contains equal scores;
  * after the workload settles, the supplement list exactly matches an
    authoritative recomputation from the SQLite file.

Usage (against `docker compose up` on :8000, for example):

    pip install httpx
    python scripts/race_check.py http://localhost:8000 /path/to/scores.db 20 16

Arguments: BASE_URL [DB_PATH] [DURATION_SECONDS] [N_CANDIDATES]
Environment: RACE_PAPER (default R, use a fresh code for re-runs),
             RACE_OUT (path for the JSON report; default /tmp/race_check.json).

Exit code is non-zero if any invariant is violated or requests fail.
"""
from __future__ import annotations

import json
import os
import random
import sqlite3
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

BASE = sys.argv[1].rstrip("/") if len(sys.argv) > 1 else "http://localhost:8000"
DB_PATH = sys.argv[2] if len(sys.argv) > 2 else os.environ.get("RACE_DB", "")
DURATION = float(sys.argv[3]) if len(sys.argv) > 3 else 20.0
N = int(sys.argv[4]) if len(sys.argv) > 4 else 16
PAPER = os.environ.get("RACE_PAPER", "R")
OUT = os.environ.get("RACE_OUT", "/tmp/race_check.json")

stop = threading.Event()
violations: list[dict] = []
vlock = threading.Lock()
stats = {"list": 0, "detail": 0, "supp": 0, "err": 0}
slock = threading.Lock()


def record(kind: str, detail: dict) -> None:
    with vlock:
        if len(violations) < 100:
            violations.append({"kind": kind, **detail})
    print(f"[VIOLATION] {kind}: {json.dumps(detail, ensure_ascii=False)[:600]}", flush=True)


def iso(dt: datetime) -> str:
    return dt.replace(tzinfo=timezone.utc).isoformat()


def parse_ts(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(timezone.utc).replace(tzinfo=None)


def check_orders_payload(payload: list[dict], source: str) -> None:
    all_ships: list[dict] = []
    for o in payload:
        ships = o.get("shipments") or []
        expect_status = "shipped" if ships else "created"
        if o.get("status") != expect_status:
            record(
                "status_mismatch",
                {
                    "source": source,
                    "order_no": o.get("order_no"),
                    "status": o.get("status"),
                    "shipment_count": len(ships),
                    "batches": [s.get("batch_no") for s in ships],
                },
            )
        for s in ships:
            all_ships.append(s)
            if not s.get("batch_no"):
                record("null_batch", {"source": source, "order_no": o.get("order_no"), "shipment_id": s.get("id")})
    ranked = sorted(all_ships, key=lambda s: (parse_ts(s["shipped_at"]), s["id"]))
    for rank, s in enumerate(ranked, start=1):
        expected = f"B{rank:04d}"
        if s.get("batch_no") != expected:
            record(
                "batch_rank_mixed",
                {
                    "source": source,
                    "shipment_id": s.get("id"),
                    "shipped_at": s.get("shipped_at"),
                    "got": s.get("batch_no"),
                    "expected_rank": expected,
                    "response_batches": [(x["id"], x.get("batch_no"), x["shipped_at"]) for x in ranked],
                },
            )
            break


def check_supplement_payload(entries: list[dict], source: str) -> None:
    seen = set()
    for e in entries:
        cn = e.get("candidate_no")
        if cn in seen:
            record("duplicate_candidate_row", {"source": source, "candidate_no": cn})
        seen.add(cn)
        for key in ("order_no", "last_shipped_at", "last_batch_no"):
            if e.get(key) in (None, ""):
                record("supplement_missing_field", {"source": source, "candidate_no": cn, "field": key})
        if not isinstance(e.get("latest_total"), int) or not isinstance(e.get("last_shipped_score"), int):
            record("supplement_bad_score_type", {"source": source, "entry": e})
        if e["latest_total"] == e["last_shipped_score"]:
            record("supplement_should_be_excluded", {"source": source, "entry": e})


def setup(client: httpx.Client) -> tuple[list[str], list[str]]:
    r = client.post("/paper-types", json={"code": PAPER, "name": f"Race {PAPER}"})
    assert r.status_code in (201, 409), r.text
    r = client.put(
        f"/paper-types/{PAPER}/questions",
        json=[
            {"number": 1, "score": 10, "correct_answer": "A"},
            {"number": 2, "score": 10, "correct_answer": "B"},
            {"number": 3, "score": 10, "correct_answer": "C"},
        ],
    )
    assert r.status_code == 201, r.text
    nos = [f"{PAPER}{i:03d}" for i in range(N)]
    for no in nos:
        r = client.post(
            "/answer-sheets",
            json={
                "paper_type": PAPER,
                "candidate_no": no,
                "name": f"考生{no}",
                "answers": [
                    {"number": 1, "response": "A"},
                    {"number": 2, "response": "B"},
                    {"number": 3, "response": "C"},
                ],
            },
        )
        assert r.status_code == 201, r.text
    r = client.post("/delivery-orders", json={"candidate_nos": nos})
    assert r.status_code == 201, r.text
    orders = r.json()
    assert len(orders) == N
    return nos, [o["order_no"] for o in orders]


def writer(client: httpx.Client, order_nos: list[str], nos: list[str]) -> None:
    base = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
    wave1 = list(enumerate(order_nos))
    random.Random(42).shuffle(wave1)
    for i, ono in wave1:
        if stop.is_set():
            return
        ts = base + timedelta(minutes=i * 7)
        r = client.post(f"/delivery-orders/{ono}/shipments", json={"shipped_at": iso(ts)})
        if r.status_code != 201:
            record("ship_register_failed", {"order": ono, "status": r.status_code, "body": r.text[:300]})
        time.sleep(0.002)
    late_nos = nos[: max(1, N // 5)]
    r = client.post("/delivery-orders", json={"candidate_nos": late_nos})
    if r.status_code != 201:
        record("redelivery_order_failed", {"status": r.status_code, "body": r.text[:300]})
        return
    new_orders = [o["order_no"] for o in r.json()]
    random.Random(99).shuffle(new_orders)
    for j, ono in enumerate(new_orders):
        if stop.is_set():
            return
        ts = base - timedelta(hours=3) + timedelta(minutes=j * 5)
        r = client.post(f"/delivery-orders/{ono}/shipments", json={"shipped_at": iso(ts)})
        if r.status_code != 201:
            record("late_ship_register_failed", {"order": ono, "status": r.status_code, "body": r.text[:300]})
        time.sleep(0.002)


def corrector(client: httpx.Client) -> None:
    flip = False
    end = time.time() + DURATION
    while time.time() < end and not stop.is_set():
        key = "A" if flip else "B"
        flip = not flip
        r = client.patch(f"/paper-types/{PAPER}/questions/2", json={"correct_answer": key})
        if r.status_code != 200:
            record("correction_failed", {"status": r.status_code, "body": r.text[:200]})
        time.sleep(0.03)


def reader(client: httpx.Client, idx: int) -> None:
    rnd = random.Random(1000 + idx)
    while not stop.is_set():
        try:
            r = client.get("/delivery-orders")
            with slock:
                stats["list"] += 1
            if r.status_code == 200:
                check_orders_payload(r.json(), "list")
            else:
                with slock:
                    stats["err"] += 1
                record("list_http_error", {"status": r.status_code, "body": r.text[:200]})
            if rnd.random() < 0.25:
                ono = f"D{rnd.randint(1, N + 8):04d}"
                rd = client.get(f"/delivery-orders/{ono}")
                with slock:
                    stats["detail"] += 1
                if rd.status_code == 200:
                    o = rd.json()
                    ships = o.get("shipments") or []
                    if o.get("status") != ("shipped" if ships else "created"):
                        record("status_mismatch_detail", {"order_no": ono, "status": o.get("status"), "ships": len(ships)})
                elif rd.status_code != 404:
                    record("detail_http_error", {"order": ono, "status": rd.status_code})
            rs = client.get("/supplement-list", params={"paper_type": PAPER})
            with slock:
                stats["supp"] += 1
            if rs.status_code == 200:
                check_supplement_payload(rs.json(), "supplement")
            else:
                with slock:
                    stats["err"] += 1
                record("supp_http_error", {"status": rs.status_code, "body": rs.text[:200]})
        except Exception as exc:  # noqa: BLE001
            with slock:
                stats["err"] += 1
            record("reader_exception", {"error": repr(exc)})
        time.sleep(0.005)


def authoritative_supplement(db_path: str, paper: str) -> dict[str, dict]:
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    rows = con.execute(
        """
        SELECT s.id AS sid, s.shipped_at AS sat, s.batch_no AS batch,
               s.score_at_ship AS ship_score, o.order_no AS order_no,
               sh.candidate_no AS candidate_no, sh.name AS name,
               pt.code AS ptcode,
               (SELECT COALESCE(SUM(q.score),0)
                  FROM answers a JOIN questions q ON q.id = a.question_id
                 WHERE a.sheet_id = sh.id AND a.response = q.correct_answer) AS cur
          FROM shipments s
          JOIN delivery_orders o ON o.id = s.delivery_order_id
          JOIN answer_sheets sh ON sh.id = o.sheet_id
          JOIN paper_types pt ON pt.id = sh.paper_type_id
         WHERE pt.code = ?
         ORDER BY s.shipped_at ASC, s.id ASC
        """,
        (paper,),
    ).fetchall()
    latest: dict[str, sqlite3.Row] = {}
    for row in rows:
        latest[row["candidate_no"]] = row
    out: dict[str, dict] = {}
    for cn, row in latest.items():
        if row["cur"] != row["ship_score"]:
            out[cn] = {
                "candidate_no": cn,
                "order_no": row["order_no"],
                "latest_total": row["cur"],
                "last_shipped_score": row["ship_score"],
                "last_shipped_at": row["sat"],
                "last_batch_no": row["batch"],
                "name": row["name"],
                "paper_type": row["ptcode"],
            }
    con.close()
    return out


def main() -> int:
    with httpx.Client(base_url=BASE, timeout=15.0) as client:
        nos, order_nos = setup(client)
        print(f"setup done: paper={PAPER} {N} candidates, first orders {order_nos[:1]}", flush=True)

        threads = [threading.Thread(target=reader, args=(client, i), daemon=True) for i in range(6)]
        for t in threads:
            t.start()
        w = threading.Thread(target=writer, args=(client, order_nos, nos), daemon=True)
        w.start()
        c = threading.Thread(target=corrector, args=(client,), daemon=True)
        c.start()

        time.sleep(DURATION)
        stop.set()
        w.join(timeout=15)
        c.join(timeout=5)
        for t in threads:
            t.join(timeout=15)
        time.sleep(1.0)

        lst = client.get("/delivery-orders").json()
        check_orders_payload(lst, "quiescent-list")
        supp = client.get("/supplement-list", params={"paper_type": PAPER}).json()
        check_supplement_payload(supp, "quiescent-supp")

    mismatches: list[dict] = []
    expected: dict[str, dict] = {}
    if DB_PATH and Path(DB_PATH).exists():
        expected = authoritative_supplement(DB_PATH, PAPER)
        got = {e["candidate_no"]: e for e in supp}
        for cn, exp in expected.items():
            g = got.get(cn)
            if g is None:
                mismatches.append({"candidate": cn, "problem": "missing in API", "expected": exp})
                continue
            if (
                g["order_no"] != exp["order_no"]
                or g["last_batch_no"] != exp["last_batch_no"]
                or g["last_shipped_score"] != exp["last_shipped_score"]
                or g["latest_total"] != exp["latest_total"]
                or parse_ts(g["last_shipped_at"]) != parse_ts(exp["last_shipped_at"])
            ):
                mismatches.append({"candidate": cn, "expected": exp, "got": g})
        for cn in got:
            if cn not in expected:
                mismatches.append({"candidate": cn, "problem": "unexpected row", "got": got[cn]})
    else:
        print(f"DB_PATH {DB_PATH!r} not provided/found; skipping DB reconciliation", flush=True)

    report = {"violations": violations, "mismatches": mismatches, "stats": stats}
    Path(OUT).write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str))

    print("\n=== race summary ===")
    print("target:", BASE, "paper:", PAPER)
    print("stats:", stats)
    print("violations observed during race:", len(violations))
    if expected:
        print("quiescent supplement candidates: api=", sorted(e["candidate_no"] for e in supp), "db=", sorted(expected))
        print("quiescent reconciliation mismatches:", len(mismatches))
    print("report written to:", OUT)
    return 1 if violations or mismatches or stats["err"] else 0


if __name__ == "__main__":
    sys.exit(main())
