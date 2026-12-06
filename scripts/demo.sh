#!/usr/bin/env bash
# End-to-end demo against a running instance (docker compose up -d).
set -euo pipefail
B=${B:-http://localhost:8000}
j() { curl -sS -H 'Content-Type: application/json' "$@"; echo; }

echo '=== 1. 卷型与题目（A 卷，4 题单选）'
j -X POST "$B/paper-types" -d '{"code":"A","name":"A 卷"}' >/dev/null
j -X PUT "$B/paper-types/A/questions" -d '[
  {"number":1,"score":20,"correct_answer":"A"},
  {"number":2,"score":20,"correct_answer":"B"},
  {"number":3,"score":20,"correct_answer":"C"},
  {"number":4,"score":40,"correct_answer":"D"}]'

echo '=== 2. 注明卷型的答卷（甲全对，乙错 Q2，丙全对）'
for row in \
  'S1:甲:ABCD' 'S2:乙:ACCD' 'S3:丙:ABCD'; do
  IFS=: read -r no name ans <<<"$row"
  j -X POST "$B/answer-sheets" -d "{\"paper_type\":\"A\",\"candidate_no\":\"$no\",\"name\":\"$name\",\"answers\":[
    {\"number\":1,\"response\":\"${ans:0:1}\"},{\"number\":2,\"response\":\"${ans:1:1}\"},
    {\"number\":3,\"response\":\"${ans:2:1}\"},{\"number\":4,\"response\":\"${ans:3:1}\"}]}" >/dev/null
done
j "$B/answer-sheets/S2"

echo '=== 3. 出单（冻结出单时总分）'
j -X POST "$B/delivery-orders" -d '{"candidate_nos":["S1","S2","S3"]}'

echo '=== 4. 乱序回报：实际 12:00/09:00/10:00 寄出，却按 3→1→2 顺序回报'
j -X POST "$B/delivery-orders/D0003/shipments" -d '{"shipped_at":"2026-12-01T12:00:00Z"}' >/dev/null
j -X POST "$B/delivery-orders/D0001/shipments" -d '{"shipped_at":"2026-12-01T09:00:00Z"}' >/dev/null
j -X POST "$B/delivery-orders/D0002/shipments" -d '{"shipped_at":"2026-12-01T10:00:00Z"}' >/dev/null
j "$B/delivery-orders" | python3 -c 'import json,sys
for o in json.load(sys.stdin):
    for s in o["shipments"]:
        print(o["order_no"], o["candidate_no"], "mailed", s["shipped_at"], "->", s["batch_no"], "score", s["score_at_ship"])'

echo '=== 5. 第一次勘误：Q2 标准答案 B→C'
j -X PATCH "$B/paper-types/A/questions/2" -d '{"correct_answer":"C"}'
j "$B/supplement-list"

echo '=== 6. 第二次勘误：Q3 C→A（乙回到出单分数，离开名单）'
j -X PATCH "$B/paper-types/A/questions/3" -d '{"correct_answer":"A"}'
j "$B/supplement-list"

echo '=== 7. 为乙补出单并迟报：实际寄出时间早于已回报的批次（乱序回填）'
j -X POST "$B/delivery-orders" -d '{"candidate_nos":["S2"]}'
j -X POST "$B/delivery-orders/D0004/shipments" -d '{"shipped_at":"2026-11-30T08:00:00Z"}'
j "$B/delivery-orders" | python3 -c 'import json,sys
for o in json.load(sys.stdin):
    for s in o["shipments"]:
        print(o["order_no"], o["candidate_no"], s["shipped_at"], "->", s["batch_no"])'

echo '=== 8. 最终补寄名单'
j "$B/supplement-list"
