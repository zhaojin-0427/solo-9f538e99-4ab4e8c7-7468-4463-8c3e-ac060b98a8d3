"""端到端业务规则测试（通过 HTTP 接口走完整事务）。"""
from __future__ import annotations


def _register(client, stall="A-01", collected="100.00"):
    r = client.post("/cashier/orders", json={"stall_no": stall, "collected_yuan": collected})
    assert r.status_code == 201, r.text
    return r.json()


def _issue(client, order_no):
    r = client.post("/payer/slips", params={"order_no": order_no})
    assert r.status_code == 201, r.text
    return r.json()


def _report(client, slip_no, paid):
    return client.post("/payer/reports", json={"slip_no": slip_no, "paid_yuan": paid})


def _stop(client, order_no, handling, counted=None, note=None):
    body = {"order_no": order_no, "handling": handling}
    if counted is not None:
        body["counted_paid_yuan"] = counted
    if note is not None:
        body["note"] = note
    return client.post("/teller/stop", json=body)


# ---------- 基础流程 ----------

def test_register_and_get_order(client):
    o = _register(client)
    assert o["order_no"].startswith("ORD")
    assert o["collected_yuan"] == "100.00"
    assert o["status"] == "registered"
    assert o["active_slip"] is None

    r = client.get(f"/orders/{o['order_no']}")
    assert r.status_code == 200
    assert r.json()["order_no"] == o["order_no"]


def test_full_flow_underpay_then_refund(client):
    """登记 100 → 领条 → 实付 60 → 止兑点清重办 → 退 40。"""
    o = _register(client)
    slip = _issue(client, o["order_no"])
    assert slip["status"] == "active"

    r = _report(client, slip["slip_no"], "60.00")
    assert r.status_code == 201
    rep = r.json()
    assert rep["paid_yuan"] == "60.00"
    assert rep["receipt_no"].startswith("RCP")
    assert rep["replayed"] is False

    r = _stop(client, o["order_no"], "reissue", counted="60.00")
    assert r.status_code == 201, r.text
    data = r.json()
    assert data["handling"] == "reissue"
    assert data["refund"]["refund_yuan"] == "40.00"
    assert data["refund"]["collected_yuan"] == "100.00"
    assert data["refund"]["paid_yuan"] == "60.00"
    assert data["status"] == "refunded"


def test_pay_zero_means_unpaid_full_refund(client):
    """报未付（0 元）→ 全额退款。"""
    o = _register(client, collected="50.00")
    slip = _issue(client, o["order_no"])
    r = _report(client, slip["slip_no"], "0")
    assert r.status_code == 201
    assert r.json()["paid_yuan"] == "0.00"

    r = _stop(client, o["order_no"], "reissue", counted="0")
    assert r.json()["refund"]["refund_yuan"] == "50.00"


def test_overpay_rejected(client):
    """实付不得超过实收。"""
    o = _register(client, collected="100.00")
    slip = _issue(client, o["order_no"])
    r = _report(client, slip["slip_no"], "100.01")
    assert r.status_code == 422
    assert r.json()["code"] == "overpay"


# ---------- 唯一付钞条 ----------

def test_only_one_active_slip_per_order(client):
    o = _register(client)
    _issue(client, o["order_no"])
    r = client.post("/payer/slips", params={"order_no": o["order_no"]})
    assert r.status_code == 409
    body = client.get(f"/orders/{o['order_no']}").json()
    assert body["active_slip"] is not None


def test_issue_unknown_order_404(client):
    r = client.post("/payer/slips", params={"order_no": "ORD99999999"})
    assert r.status_code == 404


# ---------- 同条同额重报 / 改报退回 ----------

def test_same_slip_same_amount_replay_keeps_receipt(client):
    o = _register(client)
    slip = _issue(client, o["order_no"])
    r1 = _report(client, slip["slip_no"], "30.00")
    receipt = r1.json()["receipt_no"]

    r2 = _report(client, slip["slip_no"], "30.00")
    assert r2.status_code == 201
    assert r2.json()["receipt_no"] == receipt
    assert r2.json()["replayed"] is True

    # 流水里只有一条 accepted 入账
    reps = client.get("/reports", params={"order_no": o["order_no"]}).json()
    accepted = [x for x in reps if x["accepted"]]
    assert len(accepted) == 1


def test_changed_amount_report_rejected(client):
    o = _register(client)
    slip = _issue(client, o["order_no"])
    _report(client, slip["slip_no"], "30.00")
    r = _report(client, slip["slip_no"], "40.00")
    assert r.status_code == 409
    assert r.json()["code"] == "report_rejected"

    # 原入账不动；被拒记录留痕
    reps = client.get("/reports", params={"order_no": o["order_no"]}).json()
    accepted = [x for x in reps if x["accepted"]]
    rejected = [x for x in reps if not x["accepted"]]
    assert len(accepted) == 1 and accepted[0]["paid_yuan"] == "30.00"
    assert len(rejected) == 1 and rejected[0]["paid_yuan"] == "40.00"
    assert "改报被退回" in rejected[0]["reject_reason"]


def test_report_unknown_slip_404(client):
    r = client.post("/payer/reports", json={"slip_no": "SLP0000000000", "paid_yuan": "1"})
    assert r.status_code == 404


# ---------- 止兑：先受理则不能再领条 ----------

def test_stop_first_blocks_slip_issue(client):
    o = _register(client)
    r = _stop(client, o["order_no"], "pending")
    assert r.status_code == 201
    assert r.json()["status"] == "stop_pending"

    r = client.post("/payer/slips", params={"order_no": o["order_no"]})
    assert r.status_code == 409
    assert r.json()["code"] == "stop_accepted"


def test_stop_pending_then_report_triggers_refund(client):
    """待核路径：先记待核，回报入账后自动出退款单。"""
    o = _register(client, collected="100.00")
    slip = _issue(client, o["order_no"])

    r = _stop(client, o["order_no"], "pending", note="摊主中途放弃")
    assert r.status_code == 201
    assert r.json()["refund"] is None

    # 待核期间回报入账 → 自动结算
    r = _report(client, slip["slip_no"], "70.00")
    assert r.status_code == 201
    body = client.get(f"/orders/{o['order_no']}").json()
    assert body["status"] == "refunded"
    assert body["refund"]["refund_yuan"] == "30.00"


def test_stop_reissue_after_report_uses_accepted_report(client):
    """已回报入账后再止兑：点清与入账一致则直接核实，不重复代报。"""
    o = _register(client, collected="100.00")
    slip = _issue(client, o["order_no"])
    rcpt = _report(client, slip["slip_no"], "60.00").json()["receipt_no"]

    r = _stop(client, o["order_no"], "reissue", counted="60.00")
    assert r.status_code == 201
    assert r.json()["refund"]["refund_yuan"] == "40.00"

    body = client.get(f"/orders/{o['order_no']}").json()
    assert body["accepted_report"]["receipt_no"] == rcpt  # 沿用原回报，未重开
    reps = client.get("/reports", params={"order_no": o["order_no"]}).json()
    assert len([x for x in reps if x["accepted"]]) == 1


def test_stop_reissue_count_mismatch_after_report(client):
    """点清金额与已入账实付不一致：拒绝且不动账。"""
    o = _register(client, collected="100.00")
    slip = _issue(client, o["order_no"])
    _report(client, slip["slip_no"], "60.00")

    r = _stop(client, o["order_no"], "reissue", counted="55.00")
    assert r.status_code == 422
    assert r.json()["code"] == "count_mismatch"

    body = client.get(f"/orders/{o['order_no']}").json()
    assert body["status"] == "reported"
    assert body["refund"] is None


def test_overpay_then_correct_report_succeeds(client):
    """超付被拒后，同条改用合法金额仍可正常入账。"""
    o = _register(client, collected="100.00")
    slip = _issue(client, o["order_no"])
    assert _report(client, slip["slip_no"], "120.00").status_code == 422
    r = _report(client, slip["slip_no"], "90.00")
    assert r.status_code == 201
    assert r.json()["paid_yuan"] == "90.00"


def test_pending_stop_then_reissue_is_rejected_cleanly(client):
    """待核单不能再办点清重办：返回 409 业务错误而非 500，且状态不变。"""
    o = _register(client, collected="100.00")
    _issue(client, o["order_no"])
    assert _stop(client, o["order_no"], "pending").status_code == 201

    r = _stop(client, o["order_no"], "reissue", counted="0")
    assert r.status_code == 409
    body = client.get(f"/orders/{o['order_no']}").json()
    assert body["status"] == "stop_pending"
    assert body["refund"] is None


def test_stop_pending_zero_diff_settles_without_refund(client):
    """差额为零：不出退款单，直接结清。"""
    o = _register(client, collected="80.00")
    slip = _issue(client, o["order_no"])
    _stop(client, o["order_no"], "pending")
    _report(client, slip["slip_no"], "80.00")

    body = client.get(f"/orders/{o['order_no']}").json()
    assert body["status"] == "settled"
    assert body["refund"] is None


def test_stop_reissue_revokes_active_slip_and_refunds(client):
    """点清重办：原条作废、柜员代报、立即退款；旧条不能再回报。"""
    o = _register(client, collected="100.00")
    slip = _issue(client, o["order_no"])

    r = _stop(client, o["order_no"], "reissue", counted="25.00")
    assert r.status_code == 201
    assert r.json()["refund"]["refund_yuan"] == "75.00"

    body = client.get(f"/orders/{o['order_no']}").json()
    assert body["active_slip"] is None  # 原条已作废
    assert body["accepted_report"]["source"] == "teller"
    assert body["accepted_report"]["paid_yuan"] == "25.00"

    # 作废条回报被拒
    r = _report(client, slip["slip_no"], "10.00")
    assert r.status_code == 409
    assert r.json()["code"] == "slip_revoked"


def test_stop_reissue_without_slip(client):
    """未领条直接止兑：点清金额（应为 0）代报，全额退。"""
    o = _register(client, collected="60.00")
    r = _stop(client, o["order_no"], "reissue", counted="0")
    assert r.status_code == 201
    assert r.json()["refund"]["refund_yuan"] == "60.00"
    assert r.json()["status"] == "refunded"


def test_stop_reissue_requires_counted_amount(client):
    o = _register(client)
    r = _stop(client, o["order_no"], "reissue")
    assert r.status_code == 422


def test_stop_replay_does_not_open_second_refund(client):
    """止兑重试：沿用原受理，不多开退款单。"""
    o = _register(client, collected="100.00")
    _issue(client, o["order_no"])
    r1 = _stop(client, o["order_no"], "reissue", counted="40.00")
    first_refund = r1.json()["refund"]["refund_no"]

    r2 = _stop(client, o["order_no"], "reissue", counted="40.00")
    assert r2.status_code == 201
    assert r2.json()["replayed"] is True
    assert r2.json()["refund"]["refund_no"] == first_refund

    # 退款单全表仅一张
    orders = client.get("/orders").json()
    refunds = [x["refund"] for x in orders if x["refund"]]
    assert len(refunds) == 1


def test_stop_pending_replay_returns_same_request(client):
    o = _register(client)
    _stop(client, o["order_no"], "pending")
    r = _stop(client, o["order_no"], "pending")
    assert r.status_code == 201
    assert r.json()["replayed"] is True
    assert r.json()["handling"] == "pending"


# ---------- 输入校验 ----------

def test_amount_precision_and_sign(client):
    r = client.post(
        "/cashier/orders", json={"stall_no": "A", "collected_yuan": "10.123"}
    )
    assert r.status_code == 422
    r = client.post(
        "/cashier/orders", json={"stall_no": "A", "collected_yuan": "0"}
    )
    assert r.status_code == 422
    r = client.post(
        "/cashier/orders", json={"stall_no": "", "collected_yuan": "10"}
    )
    assert r.status_code == 422


def test_invalid_handling(client):
    o = _register(client)
    r = client.post(
        "/teller/stop", json={"order_no": o["order_no"], "handling": "whatever"}
    )
    assert r.status_code == 422


# ---------- 审计 ----------

def test_event_log_records_every_step(client):
    o = _register(client, stall="B-2", collected="10.00")
    slip = _issue(client, o["order_no"])
    _report(client, slip["slip_no"], "3.50")
    _stop(client, o["order_no"], "pending")

    events = client.get("/events", params={"order_no": o["order_no"]}).json()
    types = [e["event_type"] for e in events]
    assert "order.registered" in types
    assert "slip.issued" in types
    assert "report.accepted" in types
    assert "stop.pending_accepted" in types

    # 不带单号可查全部事件
    assert len(client.get("/events").json()) >= 4
