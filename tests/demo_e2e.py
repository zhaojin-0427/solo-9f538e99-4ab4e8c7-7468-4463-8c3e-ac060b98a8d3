"""真实 HTTP 服务端到端演练脚本（不是 pytest，直接打运行中的 uvicorn）。

注意：请使用独立的演示库启动服务，避免与历史数据混淆，例如：
  MARKET_DB_PATH=/tmp/demo_$$.db uvicorn app.main:app --port 8000
"""
import json

import httpx

BASE = "http://127.0.0.1:8000"
c = httpx.Client(base_url=BASE, timeout=10)


def show(title, resp):
    print(f"\n=== {title} -> {resp.status_code}")
    try:
        print(json.dumps(resp.json(), ensure_ascii=False, indent=2))
    except Exception:
        print(resp.text)
    return resp


# 1. 收钞员登记
o1 = show("1. 收钞登记 100 元", c.post("/cashier/orders", json={"stall_no": "A-01", "collected_yuan": "100.00"})).json()
o2 = show("2. 再登记一单 50 元", c.post("/cashier/orders", json={"stall_no": "A-02", "collected_yuan": "50.00"})).json()
o3 = show("3. 再登记一单 80 元（演示待核路径）", c.post("/cashier/orders", json={"stall_no": "A-03", "collected_yuan": "80.00"})).json()

# 2. 付钞员领条
s1 = show("4. 单1 领付钞条", c.post("/payer/slips", params={"order_no": o1["order_no"]})).json()
show("5. 单1 重复领条（应 409）", c.post("/payer/slips", params={"order_no": o1["order_no"]}))
s2 = show("6. 单2 领付钞条", c.post("/payer/slips", params={"order_no": o2["order_no"]})).json()

# 3. 实付回报
r1 = show("7. 单1 回报实付 60", c.post("/payer/reports", json={"slip_no": s1["slip_no"], "paid_yuan": "60.00"})).json()
show("8. 单1 同条同额重报（沿用原回执）", c.post("/payer/reports", json={"slip_no": s1["slip_no"], "paid_yuan": "60.00"}))
show("9. 单1 改报 70（应退回 409）", c.post("/payer/reports", json={"slip_no": s1["slip_no"], "paid_yuan": "70.00"}))
show("10. 单2 报超付 50.01（应 422）", c.post("/payer/reports", json={"slip_no": s2["slip_no"], "paid_yuan": "50.01"}))
show("11. 单2 报未付 0", c.post("/payer/reports", json={"slip_no": s2["slip_no"], "paid_yuan": "0"}))

# 4. 止兑
show(
    "12. 单1 止兑-点清重办（60，退40）",
    c.post("/teller/stop", json={
        "order_no": o1["order_no"], "handling": "reissue", "counted_paid_yuan": "60.00",
    }),
)
show(
    "13. 单1 止兑重试（不多开退款单）",
    c.post("/teller/stop", json={
        "order_no": o1["order_no"], "handling": "reissue", "counted_paid_yuan": "60.00",
    }),
)
show("14. 单1 已止兑再领条（应 409）", c.post("/payer/slips", params={"order_no": o1["order_no"]}))
show("15. 单2 止兑-点清重办（未付，全退50）", c.post("/teller/stop", json={"order_no": o2["order_no"], "handling": "reissue", "counted_paid_yuan": "0"}))

# 5. 待核路径
s3 = show("16. 单3 领条", c.post("/payer/slips", params={"order_no": o3["order_no"]})).json()
show("17. 单3 止兑-先记待核（无退款单）", c.post("/teller/stop", json={"order_no": o3["order_no"], "handling": "pending", "note": "摊主放弃，等回报"}))
show("18. 待核单再领条（应 409）", c.post("/payer/slips", params={"order_no": o3["order_no"]}))
show("19. 单3 回报实付 80（差额0，结清无退款单）", c.post("/payer/reports", json={"slip_no": s3["slip_no"], "paid_yuan": "80.00"}))

# 6. 查询审计
show("20. 全部交接单", c.get("/orders"))
show("21. 回报流水（含退回记录）", c.get("/reports"))
ev = show("22. 单1 事件流", c.get("/events", params={"order_no": o1["order_no"]})).json()

# 断言汇总（只针对本次演练创建的三单，可重复执行）
all_orders = {o["order_no"]: o for o in c.get("/orders").json()}
o1b, o2b, o3b = all_orders[o1["order_no"]], all_orders[o2["order_no"]], all_orders[o3["order_no"]]
assert o1b["status"] == "refunded"
assert o1b["refund"]["refund_yuan"] == "40.00"
assert o2b["refund"]["refund_yuan"] == "50.00"
assert o3b["status"] == "settled"
assert o3b["refund"] is None
assert any(e["event_type"] == "report.rejected" for e in c.get("/events").json())
print("\n全部演练断言通过 ✅")
