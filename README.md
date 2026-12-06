# 集市换零交接账

两个窗口的换零交接系统：**收钞窗口**收整钞登记实收，**付钞窗口**凭本单唯一付钞条付零钱并回报实付；
摊主中途放弃可办**止兑**，金额核实后按「实收 − 实付」出退款单。技术栈 FastAPI + SQLite（SQLAlchemy 2.0），
Docker Compose 一键启动，打开 `/docs` 即可演示。

## 一、业务规则与实现对照

| 需求 | 实现方式 |
| --- | --- |
| 两个窗口，收整钞 / 付零钱分开 | 接口分组：`/cashier/*`（收钞窗口）、`/payer/*`（付钞窗口）、`/teller/*`（柜员窗口） |
| 收钞员登记实收金额 | `POST /cashier/orders`，金额以「分」整数存储，杜绝浮点误差 |
| 付钞员凭**本单唯一**付钞条交钱 | `POST /payer/slips`；SQLite 部分唯一索引 `ux_slip_one_active_per_order` 保证每单仅一张 `active` 条 |
| 按条回报实付，可少付或报未付，实付≤实收 | `POST /payer/reports`，`paid_yuan=0` 即报未付；超限返回 422 `overpay` |
| 摊主放弃可办止兑，先受理止兑的单不能再领条 | `POST /teller/stop`；`stop_requests` 一单一条，领条接口见止兑记录即 409 `stop_accepted` |
| 已领条未回报：柜员点清后重办 | `handling=reissue` + `counted_paid_yuan`：原条置 `revoked`，柜员代报入账（`source=teller`），立即结算 |
| 或先记待核，等实付回报入账再办（二选一） | `handling=pending`：单据置 `stop_pending`；之后付钞员正常回报，入账时自动结算 |
| 金额核实后才出退款单，退款=实收−实付 | `_settle()`：差额>0 出 `refund_slips`（CHECK 约束强校验公式），差额=0 不出单直接 `settled` |
| 收付记录可查 | `GET /orders`、`GET /orders/{no}`、`GET /reports`、`GET /events` 全量留痕 |
| 同条同额重报沿用原回执 | 重复提交同金额：返回原 `receipt_no` 且 `replayed=true`，不重复入账 |
| 改报退回 | 金额不一致：返回 409 `report_rejected`，原入账不动；被拒记录（`accepted=false`）与事件留痕可查 |
| 止兑重试不多开退款单 | 已有止兑记录时原样返回（`replayed=true`），`refund_slips.order_id` 唯一约束兜底 |

### 单据状态机

```
registered ──领条──> slip_issued ──回报──> reported
     │                   │
     │止兑(pending)      │止兑(reissue,点清代报)
     ▼                   ▼
 stop_pending ──回报入账──> refunded（差额>0）/ settled（差额=0）
 reported ──止兑(点清与入账一致)──> refunded / settled
```

## 二、启动方式

### Docker Compose（推荐）

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000/docs
```

SQLite 数据文件放在命名卷 `market-data`（容器内 `/data/market.db`），容器重建数据不丢。
健康检查：`GET /health`。

### 本地直接运行

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
MARKET_DB_PATH=./data/market.db uvicorn app.main:app --reload --port 8000
```

## 三、接口一览（详见 /docs）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/cashier/orders` | 登记实收，建交接单 |
| POST | `/payer/slips?order_no=` | 领取本单唯一付钞条 |
| POST | `/payer/reports` | 按条回报实付（body：`slip_no`、`paid_yuan`） |
| POST | `/teller/stop` | 止兑：`handling=pending` 或 `reissue`（后者必带 `counted_paid_yuan`） |
| GET | `/orders`、`/orders/{order_no}` | 单据查询（含有效条、入账回报、退款单） |
| GET | `/reports?order_no=` | 回报流水（含被退回的改报） |
| GET | `/events?order_no=` | 操作事件流 |

### 演示序列（可直接在 /docs 的 Try it out 执行）

```bash
# 1. 收钞登记 100 元
curl -X POST localhost:8000/cashier/orders -H 'Content-Type: application/json' \
  -d '{"stall_no":"A-01","collected_yuan":"100.00"}'
# 2. 领付钞条（用上一步 order_no）
curl -X POST 'localhost:8000/payer/slips?order_no=ORD00000001'
# 3. 回报实付 60 元
curl -X POST localhost:8000/payer/reports -H 'Content-Type: application/json' \
  -d '{"slip_no":"SLP0000000001","paid_yuan":"60.00"}'
# 4. 止兑（点清重办），核实后退 40 元
curl -X POST localhost:8000/teller/stop -H 'Content-Type: application/json' \
  -d '{"order_no":"ORD00000001","handling":"reissue","counted_paid_yuan":"60.00"}'
```

## 四、测试

```bash
pip install pytest httpx
pytest                       # 23 个用例，含 8 线程并发领条竞态
python tests/demo_e2e.py     # 对运行中的服务跑 22 步完整业务演练（需先启动服务）
```

### 并发正确性

- 每个事务以 `BEGIN IMMEDIATE` 开启，事务一开始即持有 SQLite 写锁，配合 `busy_timeout=30s` 排队；
- 「每单一张有效条」「每条一条入账回报」由数据库**部分唯一索引**兜底，应用层判断与索引双重保险；
- 测试 `test_concurrent_slip_issue_only_one_wins`：8 线程同时领条，恰好 1 成功 7 失败。

## 五、目录结构

```
app/
  database.py   引擎/会话，BEGIN IMMEDIATE、WAL、审计补提
  models.py     6 张表 + CHECK 约束 + 2 个部分唯一索引
  schemas.py    Pydantic 入参/出参，金额元↔分转换与精度校验
  services.py   全部业务规则（领条、回报、重放、改报退回、止兑、结算）
  routers.py    HTTP 路由与序列化
  main.py       应用入口、lifespan 建表、BizError 异常映射
tests/          pytest 用例 + 真实服务演练脚本
docker-compose.yml / Dockerfile / requirements.txt
```

## 六、待补项 / 已知边界

1. 本环境未安装 Docker 守护进程，compose 文件仅做了 YAML 校验与本地等价启动验证，未实跑容器；
2. 鉴权未做（窗口操作员身份目前靠接口分组约定），生产化需加认证与 RBAC；
3. SQLite 适合单机轻量场景；若多实例水平扩展，需换 PostgreSQL（部分唯一索引语法需相应调整）；
4. 退款单目前只入账不打款，对接真实出款通道需另加出款状态与对账任务；
5. 被退回的改报记录通过异常携带的审计对象在回滚后补提（见 `database.get_session`），
   若未来新增同类「拒绝但留痕」场景可复用该机制。
