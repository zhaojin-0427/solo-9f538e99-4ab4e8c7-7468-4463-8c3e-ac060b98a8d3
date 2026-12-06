"""顺序闸 RequestQueue 的单元测试：止兑优先、FIFO、无冲突不死锁。"""
from __future__ import annotations

import threading
import time

from app.scheduling import KIND_SLIP, KIND_STOP, RequestQueue


def _wait_for(predicate, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.005)
    raise AssertionError("等待条件超时未满足")


def _acquire(q: RequestQueue, kind: str, order_no: str,
             done: threading.Event, holder: list,
             started: threading.Event | None = None) -> None:
    ticket = q.acquire(kind, order_no)
    holder.append(ticket)
    if started is not None:
        started.set()
    done.wait(5)
    ticket.release()


def _enqueue_gate(q: RequestQueue, expected: list[str]) -> dict[str, threading.Event]:
    """返回每个目标单号的「已入队」事件；入队次序由调用方 start 先后 + 等待事件确定。"""
    events: dict[str, threading.Event] = {}
    for key in expected:
        events[key] = threading.Event()

    def _hook(kind, order_no):
        key = f"{kind}:{order_no}"
        if key in events:
            events[key].set()

    q.on_enqueue = _hook
    return events


def test_stop_jumps_ahead_of_waiting_same_order_slip():
    """同单：先入队的领条被后入队的止兑让路，止兑先办。"""
    q = RequestQueue()
    q.pause()  # 暂停放行，让两个请求都先在队列里排队
    enq = _enqueue_gate(q, ["slip:ORD1", "stop:ORD1"])
    admitted: list[str] = []
    admission_lock = threading.Lock()
    q.on_gate_acquired = lambda kind, order_no: admitted.append(f"{kind}:{order_no}")
    slip_done, stop_done = threading.Event(), threading.Event()
    slip_holder: list = []
    stop_holder: list = []
    t_slip = t_stop = None
    try:
        t_slip = threading.Thread(
            target=_acquire,
            args=(q, KIND_SLIP, "ORD1", slip_done, slip_holder),
        )
        t_stop = threading.Thread(
            target=_acquire,
            args=(q, KIND_STOP, "ORD1", stop_done, stop_holder),
        )
        t_slip.start()
        assert enq["slip:ORD1"].wait(5)      # 确定性确认领条先入队
        t_stop.start()
        assert enq["stop:ORD1"].wait(5)      # 再确认止兑入队
        _wait_for(lambda: q.waiting_count() == 2)
        assert slip_holder == [] and stop_holder == []
    finally:
        q.on_enqueue = None
        q.resume()  # 恢复放行：同单止兑优先获得办理权

    stop_done.set()
    t_stop.join(5)
    slip_done.set()
    t_slip.join(5)
    _wait_for(lambda: q.waiting_count() == 0)
    with admission_lock:
        assert admitted == ["stop:ORD1", "slip:ORD1"], "同单止兑应先过闸，领条让路"
    q.on_gate_acquired = None


def test_different_orders_keep_fifo_order():
    """不同单无冲突：严格按进队顺序办理，止兑不跨单插队。"""
    q = RequestQueue()
    q.pause()
    enq = _enqueue_gate(q, ["slip:ORD-A", "stop:ORD-B"])
    # 用过闸钩子记录真实「开始办理」顺序，避免依赖线程唤醒先后
    admitted: list[str] = []
    admission_lock = threading.Lock()
    q.on_gate_acquired = lambda kind, order_no: admitted.append(f"{kind}:{order_no}")
    slip_done, stop_done = threading.Event(), threading.Event()
    slip_holder: list = []
    stop_holder: list = []
    t_slip = t_stop = None
    try:
        t_slip = threading.Thread(
            target=_acquire,
            args=(q, KIND_SLIP, "ORD-A", slip_done, slip_holder),
        )
        t_stop = threading.Thread(
            target=_acquire,
            args=(q, KIND_STOP, "ORD-B", stop_done, stop_holder),
        )
        t_slip.start()
        assert enq["slip:ORD-A"].wait(5)     # ORD-A 领条确定先入队
        t_stop.start()
        assert enq["stop:ORD-B"].wait(5)
        _wait_for(lambda: q.waiting_count() == 2)
    finally:
        q.on_enqueue = None
        q.resume()

    slip_done.set()
    t_slip.join(5)
    stop_done.set()
    t_stop.join(5)
    _wait_for(lambda: q.waiting_count() == 0)
    with admission_lock:
        assert admitted == ["slip:ORD-A", "stop:ORD-B"], "不同单应严格按进队顺序过闸"
    q.on_gate_acquired = None


def test_slips_only_all_proceed_fifo_without_deadlock():
    """没有止兑时，一串领条按 FIFO 全部能办完，不死锁。"""
    q = RequestQueue()
    tickets: list = []
    for i in range(5):
        t = q.acquire(KIND_SLIP, f"ORD{i}")
        tickets.append(t)
    assert q.waiting_count() == 0  # 均已开始（依次获得闸口）
    for t in tickets:
        t.release()
    assert q.waiting_count() == 0


def test_multiple_stops_same_order_all_runnable():
    """同单多条止兑（含重试）都可办理，不会互相挡死。"""
    q = RequestQueue()
    t1 = q.acquire(KIND_STOP, "ORD1")
    t2 = q.acquire(KIND_STOP, "ORD1")
    t1.release()
    t3 = q.acquire(KIND_STOP, "ORD1")
    t2.release()
    t3.release()
    assert q.waiting_count() == 0


def test_started_ticket_not_counted_as_waiting():
    """办理中的请求不计入等待数，release 后队列清空。"""
    q = RequestQueue()
    t = q.acquire(KIND_SLIP, "ORD9")
    assert q.waiting_count() == 0
    t.release()
    assert q.waiting_count() == 0


def test_pause_blocks_admission_until_resume():
    """pause 期间请求只入队不放行，resume 后立即办理。"""
    q = RequestQueue()
    q.pause()
    holder: list = []
    done = threading.Event()
    try:
        t = threading.Thread(target=_acquire, args=(q, KIND_STOP, "ORD7", done, holder))
        t.start()
        _wait_for(lambda: q.waiting_count() == 1)
        assert holder == []
        q.resume()
        _wait_for(lambda: bool(holder))
    finally:
        done.set()
        t.join(5)
    assert q.waiting_count() == 0
