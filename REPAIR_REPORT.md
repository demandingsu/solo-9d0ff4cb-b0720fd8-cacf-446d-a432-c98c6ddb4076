# 寄送单 / 补寄名单一致性修复报告

- 日期：2026-12-06
- 范围：`GET /delivery-orders`（列表）、`GET /delivery-orders/{order_no}`（详情）、
  `GET /supplement-list`（补寄名单），以及支撑它们的 SQLite/SQLAlchemy 读取路径。
- 结论：用户反馈的两类现象均已在本地稳定复现并修复；修复后 10 个 pytest 用例全部通过，
  并发交织自测在修复前稳定报错、修复后 0 违例；`scripts/demo.sh` 全流程通过，`/docs` 正常。
  本沙箱无 Docker（见“未完成项”），已用与容器相同的启动命令在 `0.0.0.0:8000` 做等价实测。

---

## 1. 问题复现（修复前基线）

基线代码（仓库初始归档，7 个自带测试全部通过）在**单线程顺序**场景下输出正确，
但任务指出的“已有批号却显示待寄”“新分数与旧批号同一行”属于**查询读取了不同提交状态**
的一致性缺陷。我写了并发交织脚本 `scripts/race_check.py`（开发期版本在 `/tmp/race_check.py`），
在 6 个读线程持续请求三个查询接口的同时，由写线程做：

1. 20 名考生出单并按 3→1→2 式乱序登记寄出（`shipped_at` 各自不同）；
2. 为前 8 名考生补出单，并以**早于所有已登记批次**的实际寄出时间迟报，触发全局批号重排；
3. 勘误线程每 30ms 来回切换 `Q2` 标准答案。

对修复前基线实例（`http://127.0.0.1:8124`，独立 SQLite 文件，25s）共发起
列表 458 次、详情 119 次、补寄名单 458 次，**0 个 HTTP 错误**，但响应内不变量被破坏：

- **42 条 `status_mismatch`**：列表/详情里单据状态仍是 `created`（待寄），
  却携带已分配的实寄批号。典型原文：
  - `order_no=D0010, status="created", shipments=[{"batch_no":"B0003"}]`
  - `order_no=D0002, status="created", batches=["B0001"]`（多次出现）
  - `order_no=D0020, status="created", batches=["B0001"]`
  这正是“明明已有实寄批号，状态却写着待寄”。
- **8 条 `batch_rank_mixed`**：同一份列表响应里，各寄出记录的批号来自不同次重排后的状态，
  按响应自带的 `(shipped_at, id)` 重算名次对不上，例如
  `shipment 1 got B0004 but rank expects B0003`，响应片段
  `[(2,'B0001',09:35),(3,'B0002',10:38),(1,'B0004',11:13)]`（缺 B0003、出现跳号/旧号）。
- 停止写入后的静止时刻，补寄名单与直接读库的权威重算**完全一致（0 偏差）**——
  说明数据写路径（登记 + 事务内重排）本身正确，问题只在**读路径把多个时刻的已提交状态拼进了一份结果**。

我还用一个最小会话探针确认了机制：当前 SQLAlchemy + pysqlite（`isolation_level=""`）下，
**SELECT 不会保持一个跨语句的读事务快照**；列表接口先执行一次
`SELECT ... FROM delivery_orders`（拿到 `status=created` 并留在 ORM 对象里），
序列化时再对每张单**懒加载** `order.shipments`（每张单一条独立 SELECT）。
若其间另一请求提交了寄出登记（翻状态 + 全表重排批号），这份列表就会把
“T1 时刻的单据状态”和“T2 时刻的寄出明细/批号”拼在同一行。补寄名单同理：
主 JOIN 是一条语句（寄出/单据/答卷/卷型），但随后对每名考生逐条调用
`sheet_total(db, sheet)` 再发一组 JOIN 计算当前总分，分数可能取自更晚的勘误提交，
于是出现“新分数 + 旧批号/旧行身份”的错配窗口。

另外，回归测试 `tests/test_repair.py::test_concurrent_reads_during_registration_late_report_and_correction`
在 pristine HEAD 基线（`git archive HEAD` 解到 `/tmp/baseline`）上运行**稳定失败**，
报错即 `order D0008 status='created' but shipments=['B0001']` 与 batch rank mixed；
在修复后的工作区上通过。

---

## 2. 修复内容

原则：**每个查询接口的整份结果由同一个已提交状态产出**；单据状态以寄出聚合为准；
补寄名单一行内的分数与单号/时间/批号必须来自同一条“最后实寄”记录。
写路径（出单快照、登记、按实际寄出时间全局重排批号、勘误保存）保持原业务规则不变。

### 2.1 `app/routers/delivery_orders.py`（列表 + 详情 + 登记响应）

- 新增 `order_status(order)`：状态**由寄出聚合派生**——有 `shipments` 即 `shipped`，
  否则 `created`。`_order_out` 不再直接信任可能与寄出表漂移的 `status` 列，
  从序列化层面保证“单据状态和寄出详情一致”。写路径仍在登记时把列置为 `shipped` 并提交。
- 新增 `_order_stmt()`：用 `joinedload(DeliveryOrder.shipments)` 让
  **单据 + 全部寄出明细在同一条 SQL（LEFT OUTER JOIN）中取出**；
  `list_orders`、`get_order` 统一走它（`.scalars().unique()` 处理集合 JOIN 去重），
  消除原来“先查单、再逐单懒加载寄出”的跨语句窗口。详情的 404 语义不变。
- `create_orders` 提交后、`register_shipment` 提交后，都改为用 `_get_order_or_404`
  **重新以单条聚合语句读回**再序列化；登记响应因此携带本次重排后的最终批号
  （并发下也不会回传会话身份图里的旧批号）。
- 列表/详情响应字段与 schema 完全不变（仍含 `id/order_no/candidate_no/total_score/
  status/created_at/shipments[{id,shipped_at,score_at_ship,batch_no,registered_at}]`）。

### 2.2 `app/routers/supplement.py`（补寄名单）

- 把“主 JOIN 取寄出/单据/答卷/卷型”与“逐考生 `sheet_total` 实时算分”
  合并为**一条 SELECT**：新增相关标量子查询 `_current_total`，
  按当前 `questions.score/correct_answer` 与 `answers.response` 实时求和
  （语义与 `services.sheet_total` 完全一致：答对才计分、未作答记 0），
  并在同一语句里作为 `current_total` 列返回。这样 `latest_total` 与该行的
  寄出记录字段必然来自同一个数据库快照。
- “最后实寄”选择规则不变且更明确：全部寄出行按 `(Shipment.shipped_at, Shipment.id)`
  升序、按考生号 last-wins，即取**实际寄出时间最晚（并列取登记 id 最大）**的那条 shipment；
  `order_no / last_shipped_at / last_batch_no / last_shipped_score`
  全部取自这同一条 shipment 及其所属 order，杜绝新分数与旧批号/旧单号同行。
- 过滤与进出名单规则不变：仅当 `current_total != shipment.score_at_ship` 才列出；
  分数回到所寄分数的考生自动消失；`?paper_type=` 过滤保留（同一考生一张答卷、
  所有单同卷型，过滤不改变“最后实寄”的归属）。

### 2.3 `app/db.py`（并发健壮性）

- 增加 SQLite `connect` 事件钩子，每条连接执行
  `PRAGMA busy_timeout=10000`（并发读写时等待写锁，避免偶发 `database is locked`）
  与 `PRAGMA foreign_keys=ON`（落实模型里声明的外键与级联）。
  对非 SQLite URL 不生效；测试的每用例临时文件库同样生效。

### 2.4 测试与可复现工具

- 新增 `tests/test_repair.py`（3 个用例，自带与 `tests/test_api.py` 同风格的
  每用例独立临时库 + 模块重载夹具）：
  1. `test_list_and_detail_status_and_batch_consistency`：乱序登记 + 更早时间迟报回填，
     逐行断言列表/详情 `status↔shipments` 一致、用响应自带 `(shipped_at,id)`
     重算全局批号名次（B0001…B0004 回填正确），详情与列表逐字段一致；
  2. `test_supplement_row_pairs_new_score_with_last_actual_shipment`：
     同一考生两张单、两次实寄分数不同（10→20），中间勘误、再勘误把实时分改回 10，
     断言名单行的 `latest_total=10` 与**最后一次实寄**（D0002 / 2026-12-02T09:00Z /
     B0002 / `last_shipped_score=20`）严格同行对应；再勘误使实时分回到 20 后自动离名单；
     含卷型过滤断言；
  3. `test_concurrent_reads_during_registration_late_report_and_correction`：
     4 读线程 + 乱序登记/迟报写线程 + 勘误线程交织 7s，每个列表响应都跑不变量校验，
     结束后静止终读再校验，断言 0 违例且读请求确实发生（≥20 次列表）。
- `pytest.ini` 增加 `pythonpath = .`，保证直接用 `pytest` 控制台命令也能导入 `app`。
- 新增 `scripts/race_check.py`：上面并发自测的可交付黑盒版本
  （`python scripts/race_check.py http://localhost:8000 <scores.db路径> 20 16`，
  需 `httpx`；支持 `RACE_PAPER`/`RACE_OUT` 环境变量；静止后用只读 SQLite 连接
  权威重算补寄名单并逐项比对，违例时退出码非 0）。

未改动：批号重排算法 `services.resequence_batches`（按 `(shipped_at,id)` 排序、
事务内先清空再赋 `B%04d`）、出单快照、勘误接口、Dockerfile/compose、既有 7 个测试。
“一张寄送单一条寄出记录（重复登记 409），补寄=再出一张新单”的既有契约保持不变
（补寄名单本就跨同一考生的多张单取最后实寄）。

---

## 3. 实测结果

### 3.1 单元/回归测试

命令（项目虚拟环境，依赖按 `requirements.txt` 锁定版本 + pytest/httpx）：

```bash
/tmp/score-venv/bin/python -m pytest -q
# 10 passed, 2 warnings in ~11.5s   （既有 7 + 新增 3）
# 连续重复 3 次均为 10 passed，无 flake。
```

新增并发用例的判别力验证：把 `tests/test_repair.py` 拷到 `git archive HEAD`
解出的 pristine 基线 `/tmp/baseline` 运行：

```text
FAILED tests/test_repair.py::test_concurrent_reads_during_registration_late_report_and_correction
E AssertionError: consistency violations under concurrency:
E   order D0008 status='created' but shipments=['B0001']
E   ... batch rank mixed ... got 'B0003' but rank 2 expects 'B0002'
1 failed, 2 passed
```

修复后同一文件在工作区 `3 passed`；全量 `10 passed`。

### 3.2 并发交织黑盒（修复前 vs 修复后，同一脚本、同强度）

| 实例 | 时长/考生 | 列表/详情/名单请求 | HTTP 错误 | 状态不一致 | 批号混态 | 静止后与库权威比对 |
|---|---|---|---|---|---|---|
| 修复前基线 :8124 | 25s / 20 | 458 / 119 / 458 | 0 | ≥42（脚本上限内 42 条） | 8 | 0 偏差 |
| 修复后 :8125 | 25s / 20 | 944 / 237 / 944 | 0 | 0 | 0 | 0 偏差 |
| 修复后 :8000（含 demo 数据） | 20s / 16 | 897 / 230 / 897 | 0 | 0 | 0 | 0 偏差 |
| 交付脚本 `scripts/race_check.py` 对 :8000（PAPER=Q） | 12s / 12 | 509 / 145 / 509 | 0 | 0 | 0 | 0 偏差 |

证据文件：基线 `/tmp/race/baseline-violations.json`（50 条上限记录：
42 status_mismatch + 8 batch_rank_mixed）；修复后 `/tmp/race/fixed-violations.json`、
`/tmp/final-demo/race-violations.json`、`/tmp/race-delivered.json` 均为空违例。

### 3.3 端到端演示（`scripts/demo.sh`，对 `http://localhost:8000`）

用与 Dockerfile 完全相同的启动命令做等价运行：

```bash
DATABASE_URL="sqlite:////tmp/final-demo/data/scores.db" \
  /tmp/score-venv/bin/python -m uvicorn app.main:app --host 0.0.0.0 --port 8000
B=http://localhost:8000 bash scripts/demo.sh   # exit 0
```

关键输出（修复后代码，与期望业务规则一致）：

- 乱序回报（实际 09:00/10:00/12:00，按 3→1→2 回报）后：
  `D0001/S1 09:00 -> B0001`、`D0002/S2 10:00 -> B0002`、`D0003/S3 12:00 -> B0003`。
- 两轮勘误（Q2 B→C、Q3 C→A）后，乙（S2）实时总分回到所寄 80，自动离开补寄名单；
  名单剩 S1、S3（实时 60 vs 所寄 100）。
- 为乙补出 D0004 并以 `2026-11-30T08:00Z`（早于全部已登记批次）迟报：
  登记响应直接返回 `status="shipped"` 与 `batch_no="B0001"`；全量重排为
  `D0004 -> B0001`、`D0001 -> B0002`、`D0002 -> B0003`、`D0003 -> B0004`。
- 最终 `GET /supplement-list`：S1 行 `order_no=D0001, last_shipped_at=2026-12-01T09:00Z,
  last_batch_no=B0002, latest_total=60, last_shipped_score=100`；
  S3 行 `D0003 / 12:00 / B0004 / 60 vs 100`——单号、时间、批号都对应各自最后实寄。

### 3.4 `/docs` 与接口面

- `GET /docs` → `200 text/html; charset=utf-8`，页面含 Swagger UI 与 `openapi.json` 引用；
- `GET /openapi.json` → 200，共 10 个路径（paper-types 3、answer-sheets 2、
  delivery-orders 4、supplement-list 1、health 1）；
- `GET /health` → `{"status":"ok", ...表清单}`。

### 3.5 Docker Compose 核对

- 本沙箱内**没有** `docker`/`docker-compose`/`podman` 可执行文件、
  没有 `/var/run/docker.sock`、无 sudo/root，且 `download.docker.com` 与
  GitHub Releases 在本环境被重置/超时（PyPI 可达，依赖已按锁版本装好）。
  因此 `docker compose up -d --build` 在本机**无法实际执行**（与上一轮 README 的环境限制相同）。
- 已做的核对：`docker-compose.yml` 通过 PyYAML 解析，服务/端口/环境变量/卷结构正确
  （`api` 构建 `.`，`8000:8000`，`DATABASE_URL=sqlite:////data/scores.db`，
  命名卷 `scores-data:/data`）；`Dockerfile` 的 `CMD ["uvicorn","app.main:app",
  "--host","0.0.0.0","--port","8000"]` 与我在 :8000 的等价实测命令一致；
  `requirements.txt` 锁定的 fastapi 0.165.2 / uvicorn 0.55.0 / SQLAlchemy 2.1.10 /
  pydantic 2.14.4 已在 Python 3.11 虚拟环境成功安装并通过全部测试。
- 在具备 Docker 的机器上交付方式不变：
  `docker compose up -d --build` 后访问 `http://localhost:8000/docs`，
  另开终端 `B=http://localhost:8000 bash scripts/demo.sh`，
  以及 `python scripts/race_check.py http://localhost:8000 /data/scores.db`
  （容器内路径；宿主机可对命名卷或直接省略 DB_PATH 跳过库对账）。

---

## 4. 改动文件清单

| 文件 | 类型 | 说明 |
|---|---|---|
| `app/routers/delivery_orders.py` | 修改 | 单语句聚合预载；状态由寄出聚合派生；读回一致快照 |
| `app/routers/supplement.py` | 修改 | 单条 SELECT + 相关子查询实时总分；行内字段同源同快照 |
| `app/db.py` | 修改 | SQLite `busy_timeout` / `foreign_keys` 连接 PRAGMA |
| `tests/test_repair.py` | 新增 | 3 个回归用例（顺序一致性、补寄行归属、并发交织） |
| `scripts/race_check.py` | 新增 | 可复现的并发一致性黑盒检查器（退出码反映结果） |
| `pytest.ini` | 修改 | 增加 `pythonpath = .` |
| `REPAIR_REPORT.md` | 新增 | 本报告 |
| `README.md` | 修改 | 更新本轮修复与实测结果说明 |

所有改动均在工作区；未执行 git commit（用户未要求）。

---

## 5. 未完成项 / 环境限制

1. **Docker Compose 未在本沙箱实际启动**：环境无 Docker 二进制/守护进程/socket 且无 root，
   外部镜像/二进制源不可达；已用相同 uvicorn 命令 + 相同 `DATABASE_URL` 形态在 :8000
   完成等价的 `/docs`、demo 与并发自测。请在有 Docker 的环境按 3.5 节命令做一次容器冒烟。
2. 并发验证针对“单进程 uvicorn/TestClient + SQLite 文件库 + 线程交织”，未做
   多进程/多实例与高并发压测；批号重排仍是每次登记后 O(寄出记录数) 的全表更新，
   适合补寄规模。修复后读接口为单语句一致读，写事务内的重排仍原子提交。
3. `/docs` 的 Swagger UI 前端静态资源默认从 CDN 加载；本地保证 `/docs` 页面与
   `/openapi.json` 可访问，完全离线的浏览器可能需要自行托管 Swagger 资源。
4. 既有产品边界未变：无鉴权、无分页、无审计人字段；一张寄送单对应一条寄出记录，
   多次补寄通过“已寄出后再开新单”实现（`tests/test_api.py` 固化了 409/201 契约）。
   若后续要求“同一单多次寄出”，需把 `Shipment.delivery_order_id` 的唯一约束放开并
   调整重复登记 409 逻辑；补寄名单的取数规则（跨单按 `(shipped_at,id)` 取最后实寄）
   已能兼容。
5. 测试环境额外安装了 `pytest` 与 `httpx`（`httpx` 是现有 `TestClient` 的运行依赖，
   基线 `requirements.txt` 未列测试依赖；评分环境通常自备）。
