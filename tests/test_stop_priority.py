"""止兑优先顺序闸的 HTTP 端到端自测。

覆盖题目要求的三种情形：
  1. 两笔都在服务里排队、同一张单：止兑先办成，等候的领条按原规则 409 退回；
  2. 止兑没办成（422 校验失败，不产生止兑记录）：领条照原规则正常办成；
  3. 领条已开始办理：止兑只能在其后排队，先开始的不被插队。
另含跨单 FIFO 对照：不同单无冲突时按进队顺序办理。
"""
from __future__ import annotations

import threading
import time

from fastapi.testclient import TestClient

from app.main import app
from app.scheduling import KIND_SLIP, request_queue


def _wait_for(predicate, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.005)
    raise AssertionError("等待条件超时未满足")


def _register(client, stall="P-1", collected="100.00"):
    r = client.post("/cashier/orders", json={"stall_no": stall, "collected_yuan": collected})
    assert r.status_code == 201, r.text
    return r.json()["order_no"]


class _Worker(threading.Thread):
    """带返回值捕获的请求线程；每个线程用各自的 TestClient（portal 不跨线程共享）。"""

    def __init__(self, fn):
        super().__init__()
        self._fn = fn
        self.response = None
        self.error = None

    def run(self):
        local = TestClient(app)
        try:
            self.response = self._fn(local)
        except Exception as exc:  # noqa: BLE001 - 测试线程需要把异常带回主线程断言
            self.error = exc
        finally:
            local.close()


def _install_enqueue_events(keys: list[str]) -> dict[str, threading.Event]:
    """装入队钩子，返回各 kind:order_no 的入队事件，确定性同步入队先后。"""
    events = {key: threading.Event() for key in keys}

    def _hook(kind, order_no):
        key = f"{kind}:{order_no}"
        if key in events:
            events[key].set()

    request_queue.on_enqueue = _hook
    return events


# ---------- 情形一：止兑办成，等候领条按原规则退回 ----------

def test_queued_stop_wins_then_slip_rejected(client):
    main = TestClient(app)
    order_no = _register(main)

    request_queue.pause()  # 暂停放行，制造「两笔都在服务里排队」
    enq = _install_enqueue_events([f"slip:{order_no}", f"stop:{order_no}"])
    try:
        w_slip = _Worker(lambda c: c.post(
            "/payer/slips", params={"order_no": order_no}
        ))
        w_stop = _Worker(lambda c: c.post(
            "/teller/stop",
            json={"order_no": order_no, "handling": "reissue",
                  "counted_paid_yuan": "0"},
        ))

        w_slip.start()                                  # 领条进队在前
        assert enq[f"slip:{order_no}"].wait(5)
        w_stop.start()                                  # 止兑进队在后
        assert enq[f"stop:{order_no}"].wait(5)
        _wait_for(lambda: request_queue.waiting_count() == 2)
    finally:
        request_queue.on_enqueue = None
        request_queue.resume()  # 恢复放行：按规则同单止兑先办

    w_slip.join(10)
    w_stop.join(10)
    assert w_stop.error is None and w_slip.error is None

    # 止兑受理成功并全额退款
    assert w_stop.response.status_code == 201, w_stop.response.text
    stop_body = w_stop.response.json()
    assert stop_body["status"] == "refunded"
    assert stop_body["refund"]["refund_yuan"] == "100.00"

    # 等候的领条按原规则被退回，回包与非排队场景完全一致
    assert w_slip.response.status_code == 409
    assert w_slip.response.json()["code"] == "stop_accepted"

    body = main.get(f"/orders/{order_no}").json()
    assert body["active_slip"] is None
    assert body["status"] == "refunded"

    # 事件流：有止兑受理、无领条发出
    events = main.get("/events", params={"order_no": order_no}).json()
    types = [e["event_type"] for e in events]
    assert "stop.reissue_accepted" in types
    assert "slip.issued" not in types
    main.close()


# ---------- 情形二：止兑没办成，领条照原规则办理 ----------

def test_failed_stop_does_not_block_waiting_slip(client):
    main = TestClient(app)
    order_no = _register(main)

    request_queue.pause()
    enq = _install_enqueue_events([f"slip:{order_no}", f"stop:{order_no}"])
    try:
        w_slip = _Worker(lambda c: c.post(
            "/payer/slips", params={"order_no": order_no}
        ))
        # reissue 缺 counted_paid_yuan：422，止兑不受理、不留止兑记录
        w_stop = _Worker(lambda c: c.post(
            "/teller/stop", json={"order_no": order_no, "handling": "reissue"}
        ))
        w_slip.start()
        assert enq[f"slip:{order_no}"].wait(5)
        w_stop.start()
        assert enq[f"stop:{order_no}"].wait(5)
        _wait_for(lambda: request_queue.waiting_count() == 2)
    finally:
        request_queue.on_enqueue = None
        request_queue.resume()

    w_slip.join(10)
    w_stop.join(10)
    assert w_stop.error is None and w_slip.error is None

    assert w_stop.response.status_code == 422, w_stop.response.text
    # 止兑没办成 → 领条照原规则办成，回包不变
    assert w_slip.response.status_code == 201, w_slip.response.text
    slip_body = w_slip.response.json()
    assert slip_body["status"] == "active"

    body = main.get(f"/orders/{order_no}").json()
    assert body["active_slip"]["slip_no"] == slip_body["slip_no"]
    assert body["status"] == "slip_issued"
    main.close()


# ---------- 情形三：领条已开始办理，止兑排队不插队 ----------

def test_started_slip_runs_first_stop_waits(client):
    main = TestClient(app)
    order_no = _register(main)

    # 用观测钩子在领条「过闸后、进入业务逻辑前」挂住它，确定性模拟
    # 「已开始办理、尚未办完」：此时它已离开等待队列，止兑随后获得闸口。
    slip_in_gate = threading.Event()
    release_slip = threading.Event()

    def hook(kind, no):
        if kind == KIND_SLIP and no == order_no:
            slip_in_gate.set()
            release_slip.wait(10)

    request_queue.on_gate_acquired = hook
    try:
        w_slip = _Worker(lambda c: c.post(
            "/payer/slips", params={"order_no": order_no}
        ))
        w_slip.start()
        assert slip_in_gate.wait(5), "领条应已过闸、开始办理"
        _wait_for(lambda: request_queue.waiting_count() == 0)  # 领条不在等待队列

        # 止兑此时入队：领条已在办理中，闸口不抢占进行中的请求，
        # 止兑只能在领条之后开始（SQLite 写锁再保证事务提交顺序）。
        w_stop = _Worker(lambda c: c.post(
            "/teller/stop",
            json={"order_no": order_no, "handling": "reissue",
                  "counted_paid_yuan": "0"},
        ))
        w_stop.start()
        _wait_for(lambda: request_queue.waiting_count() == 0)  # 止兑也已过闸在等写锁

        release_slip.set()  # 放行领条：先开始的先办完

        w_slip.join(10)
        assert w_slip.error is None
        assert w_slip.response.status_code == 201, w_slip.response.text
        slip_no = w_slip.response.json()["slip_no"]

        w_stop.join(10)
        assert w_stop.error is None
        # 止兑随后办理：领条已发，走 reissue 原条作废、柜员代报 0、全退
        assert w_stop.response.status_code == 201, w_stop.response.text
        assert w_stop.response.json()["refund"]["refund_yuan"] == "100.00"
    finally:
        request_queue.on_gate_acquired = None

    body = main.get(f"/orders/{order_no}").json()
    assert body["active_slip"] is None
    assert body["status"] == "refunded"
    events = main.get("/events", params={"order_no": order_no}).json()
    types = [e["event_type"] for e in events]
    # 已开始的领条先办完：slip.issued 早于止兑受理
    assert types.index("slip.issued") < types.index("stop.reissue_accepted")
    assert any(slip_no in e["detail"] and e["event_type"] == "slip.revoked"
               for e in events)
    main.close()


# ---------- 对照：不同单无冲突，按进队顺序 FIFO ----------

def test_different_orders_strict_fifo(client):
    main = TestClient(app)
    order_a = _register(main, stall="A-1")
    order_b = _register(main, stall="B-1")

    request_queue.pause()
    enq = _install_enqueue_events([f"slip:{order_a}", f"stop:{order_b}"])
    try:
        # A 单领条先入队，B 单止兑后入队；无同单冲突 → A 先办
        w_slip = _Worker(lambda c: c.post(
            "/payer/slips", params={"order_no": order_a}
        ))
        w_stop = _Worker(lambda c: c.post(
            "/teller/stop",
            json={"order_no": order_b, "handling": "reissue",
                  "counted_paid_yuan": "0"},
        ))
        w_slip.start()
        assert enq[f"slip:{order_a}"].wait(5)
        w_stop.start()
        assert enq[f"stop:{order_b}"].wait(5)
        _wait_for(lambda: request_queue.waiting_count() == 2)
    finally:
        request_queue.on_enqueue = None
        request_queue.resume()

    w_slip.join(10)
    w_stop.join(10)
    assert w_slip.response.status_code == 201
    assert w_stop.response.status_code == 201

    body_a = main.get(f"/orders/{order_a}").json()
    body_b = main.get(f"/orders/{order_b}").json()
    assert body_a["status"] == "slip_issued"   # 先入队先办
    assert body_b["status"] == "refunded"      # 后入队后办，未跨单插队
    main.close()
