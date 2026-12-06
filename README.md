# 成绩补寄 API — 实现说明

竞赛答案二次勘误后，上一次的改分可能只通知了半个班。本服务用 FastAPI + SQLite 提供
“录入 → 勘误 → 出单 → 寄出登记 → 补寄名单”的闭环，Swagger UI 在 `/docs`。

## 快速启动

```bash
docker compose up -d --build
# 打开 http://localhost:8000/docs
# 演示脚本（含连续勘误 + 乱序迟报）：
B=http://localhost:8000 bash scripts/demo.sh
```

本地无容器时：

```bash
pip install -r requirements.txt
uvicorn app.main:app --port 8000
```

## API

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/paper-types` | 新建卷型（如 `A`） |
| PUT | `/paper-types/{code}/questions` | 批量录入题号、分值、标准答案（同题号幂等覆盖） |
| GET | `/paper-types/{code}/questions` | 查看题目/分值/标准答案 |
| PATCH | `/paper-types/{code}/questions/{number}` | **按卷型 + 题号更正答案**（可同时改分值） |
| POST | `/answer-sheets` | 录入注明卷型的答卷（考生号唯一） |
| GET | `/answer-sheets/{candidate_no}` | 查看作答、每题得分与**实时总分** |
| POST | `/delivery-orders` | 为选中考生生成寄送单，**快照出单时总分** |
| GET | `/delivery-orders`、`/delivery-orders/{order_no}` | 查单（含寄出记录与批号） |
| POST | `/delivery-orders/{order_no}/shipments` | 凭单登记寄出（可带实际寄出时间，**乱序回报**） |
| GET | `/supplement-list` | 补寄名单（可按 `paper_type` 过滤） |
| GET | `/health` `/docs` | 健康检查、Swagger UI |

## 规则实现

1. **总分不缓存**：每次按当前标准答案 + 各题分值重算，勘误后立即生效。
2. **寄送单快照**：出单时把该考生当时总分写入 `delivery_orders.total_score`；之后勘误
   不改变已出的单。同一考生已有未寄出单时拒绝重复出单（409）；已寄出后允许再出补寄单。
3. **批号按实际寄出顺序**：登记寄出时记录 `shipped_at`（真实寄出时间，缺省为登记时刻）；
   每次登记后按 `(shipped_at, 登记 id)` 重排全部寄出记录并重编 `B0001…`。因此先回报的
   第三批会在更早批次迟报后自动变成正确序号，而不会沿用“先到先编”的错误号码。
   `score_at_ship` 取自对应寄送单出单快照（即实际寄出的分数）。
4. **补寄名单**：以考生为单位，取该生**按实际寄出时间最新**的一条寄出记录；仅当该生
   实时总分 != 该记录 `score_at_ship` 时列出，同时返回 `latest_total` 与
   `last_shipped_score`（另附姓名、卷型、单号、寄出时间、批号）。从未寄出者不出现；
   最新总分与最后寄出分数相同者自动离开名单。

### 关键边界

- 题目必须属于答卷所注卷型；同一答卷不能重复题号；答案只接受单字母 A–Z（大小写不敏感）。
- 一张寄送单只登记一次寄出（重复登记 409）；补寄=再出一张新单再登记。
- 批号全局唯一，重新编号在一个事务内先清空后重排。

## 一致性修复（2026-12 第二轮）

针对“已有实寄批号却显示待寄”“迟报与勘误交织时补寄名单错配新旧批号”的反馈，
三个查询接口已改为**每份结果对应同一个已提交状态**（详见
[`REPAIR_REPORT.md`](REPAIR_REPORT.md)）：

- `GET /delivery-orders` 与 `GET /delivery-orders/{order_no}` 用一条
  `joinedload` 语句取出单据与全部寄出明细，`status` 由寄出聚合派生
  （有寄出即 `shipped`），状态与寄出详情不可能在同一响应里互相矛盾；
  登记/出单响应也在提交后以单条聚合语句读回。
- `GET /supplement-list` 把寄出/单据/答卷/卷型与“按当前标准答案实时计算的
  总分”放进**同一条 SELECT**（相关子查询）；名单行的 `order_no`、
  `last_shipped_at`、`last_batch_no`、`last_shipped_score` 全部属于按
  `(shipped_at, id)` 选出的最后一次实寄。
- SQLite 连接增加 `busy_timeout=10000` 与 `foreign_keys=ON`。
- 新增 `tests/test_repair.py`（含线程交织并发一致性用例；该用例在修复前基线
  稳定复现 `status='created'` 却带批号的违例）与黑盒并发检查器
  `scripts/race_check.py`。

## 实测结果

- pytest 共 **10 个用例全部通过**（原 7 个 + 新增 3 个），连续 3 轮全量运行稳定；
  新增并发用例在 pristine HEAD 基线上失败、在修复后通过。
- 并发交织自测（6 读线程持续查询，同时乱序登记 + 早时间迟报重排批号 + 每 30ms 勘误）：
  修复前基线 458 次列表中出现 42 条“`status=created` 却有批号”和 8 条同响应批号混态
  （脚本记录上限 50 条）；修复后在 944 次列表 / 237 次详情 / 944 次名单请求中
  **0 违例、0 HTTP 错误**，静止后补寄名单与直接读库的权威重算 0 偏差。
  对 `:8000` 最终实例与交付脚本 `scripts/race_check.py` 的两轮复测同样 0 违例。
- 对真实 uvicorn 实例按 `scripts/demo.sh` 跑通完整场景（修复后代码、端口 8000）：
  3 名考生出单后按 3→1→2 乱序回报，批号最终为 B0001/B0002/B0003；两次连续勘误后，
  乙因总分回到所寄分数自动离开名单；为乙补出单并用早于所有已登记批次的时间迟报，
  批号全部回填正确（D0004→B0001，原三批顺延 B0002–B0004）；最终名单仅 S1、S3，
  每行单号/时间/批号均对应各自最后实寄。
- `/docs` 返回 200（Swagger UI），`/openapi.json` 正常（10 个路径）。
- `docker-compose.yml` 通过 YAML 解析与结构校验，依赖锁版本
  （fastapi 0.165.2 / uvicorn 0.55.0 / SQLAlchemy 2.1.10 / pydantic 2.14.4）
  已在 Python 3.11 虚拟环境实际安装并跑完测试。

## 未完成项 / 环境限制

- **本机没有 Docker/podman，也没有 docker socket 与 sudo/root**，且 Docker/GitHub
  下载源在本环境不可达，因此 `docker compose up` 与镜像构建**未能在本沙箱实际执行**；
  已用 Dockerfile 中完全相同的 uvicorn 启动命令（`--host 0.0.0.0 --port 8000`、
  相同 `DATABASE_URL` 形态）做了等价实测。在装有 Docker 的机器上执行
  `docker compose up -d --build` 即可，首次构建需镜像内可访问 PyPI。
- 无鉴权、无分页、无操作审计人字段；SQLite 单文件（卷挂载 `/data`），未做并发压测；
  批号重排是 O(寄出记录数) 的全表更新，适合补寄规模，不适合海量高频。
  修复后三个查询接口均为单语句一致读；并发自测为单进程线程模型。
- 若外部系统在迟报回填前已缓存旧批号，需要以其后查询结果为准（接口每次返回最新批号）。
- 没有实现多用户/角色、导出 Excel、通知渠道；名单只有 JSON 接口。
- 完整修复与证据见 `REPAIR_REPORT.md`。
