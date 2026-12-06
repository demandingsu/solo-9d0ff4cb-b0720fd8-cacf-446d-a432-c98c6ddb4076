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

## 实测结果

- pytest 7 个用例全通过（含快照冻结、乱序批号回填、连续三轮勘误后名单进出、
  双寄出/重复出单等错误路径）。
- 对真实 uvicorn 实例按 `scripts/demo.sh` 跑通完整场景：3 名考生出单后按 3→1→2 乱序
  回报，批号最终为 B0001/B0002/B0003；两次连续勘误后，乙因总分回到所寄分数自动离开
  名单；为乙补出单并用早于所有已登记批次的时间迟报，批号全部回填正确
  （B0001 变为新单，原三批顺延为 B0002–B0004）。
- `/docs` 与 `/openapi.json` 正常（10 个路径）。
- `docker-compose.yml` 通过 YAML 解析校验，依赖锁版本（fastapi 0.165.2 / uvicorn 0.55.0 /
  SQLAlchemy 2.1.10 / pydantic 2.14.4）。

## 未完成项 / 环境限制

- **本机没有 Docker/podman，也没有 sudo/root**，因此 `docker compose up` 与镜像构建
  **未能实际执行**；Dockerfile / compose 已按标准写法提交，运行时以本机 uvicorn + SQLite
  做了等价验证。首次在装有 Docker 的机器上启动时请留意 `pip install` 是否命中镜像内网络。
- 无鉴权、无分页、无操作审计人字段；SQLite 单文件（卷挂载 `/data`），未做并发压测。
  批号重排是 O(寄出记录数) 的全表更新，适合补寄规模，不适合海量高频。
- 若外部系统在迟报回填前已缓存旧批号，需要以其后查询结果为准（接口每次返回最新批号）。
- 没有实现多用户/角色、导出 Excel、通知渠道；名单只有 JSON 接口。
