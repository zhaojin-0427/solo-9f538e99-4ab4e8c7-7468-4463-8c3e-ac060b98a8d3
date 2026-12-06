"""进程内办理顺序调度：同一张单的「止兑」优先于排队中的「领条」。

背景：SQLite 的 BEGIN IMMEDIATE 只能保证写事务串行，谁先抢到写锁由线程
调度决定，顺序不确定。摊主等零钱时改主意的场景下，付钞员的领条请求与
柜员的止兑请求可能同时在服务里排队，业务要求同一张单先办止兑。

本模块在应用层（单进程内）加一道确定性的顺序闸，仅作用于两个写接口：
  - POST /payer/slips（领条，kind="slip"）
  - POST /teller/stop  （止兑，kind="stop"）

顺序规则：
  1. 请求入队后按 FIFO 评估；止兑请求自身始终可办，不被任何请求挡住；
  2. 领条请求若发现队列中还有同单的止兑请求（等待中或办理中），先让路；
  3. 一个请求可以开始办理，当且仅当：自身可办，且队列里排在它前面的
     请求没有一个是可办的（前方都在让路时，它才能越队先办）；
  4. 已经开始办理（离开等待、进入业务事务）的请求不会被后来的请求插队，
     闸口只决定「谁先开始」，不抢占进行中的事务；后来的止兑即使立刻
     获得闸口，也会在 SQLite 写锁上自然等先开始的领条提交。

活性论证：队列非空时必有可办请求——止兑永远自身可办；领条只会被同单
止兑挡住。沿队列取第一个自身可办的请求，它前方不存在可办的前序请求，
因此一定能开始，不会全体死等。

止兑受理后，领条请求随后进入原业务逻辑，按原规则返回 409 stop_accepted；
止兑没办成（参数/校验错误等）则不产生止兑记录，领条随后按原规则正常办理。
请求、回包、数据库结构均不改变，本模块只调整开始办理的顺序。

实现为进程内单例（threading.Condition + FIFO 队列），与 Dockerfile 中
uvicorn --workers 1 的单进程多线程部署匹配；多进程部署需另换跨进程方案。
"""
from __future__ import annotations

import threading
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass

# 请求种类
KIND_SLIP = "slip"  # 付钞窗口领条
KIND_STOP = "stop"  # 柜员窗口止兑


@dataclass
class _Ticket:
    """队列中的一个办理位次。"""

    seq: int
    kind: str
    order_no: str
    _queue: "RequestQueue"
    started: bool = False
    _released: bool = False

    def release(self) -> None:
        if not self._released:
            self._released = True
            self._queue._remove(self)


class RequestQueue:
    """单进程请求顺序闸。"""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        # 已入队、尚未 release 的请求（含办理中），保持进队顺序
        self._tickets: deque[_Ticket] = deque()
        # 每张单当前在队（等待或办理中）的止兑请求数，用于判断领条是否让路
        self._stop_present: dict[str, int] = {}
        self._seq = 0
        # 暂停放行：True 时新请求只入队、不开始办理（测试造排队 / 运维摘流用）
        self._paused = False
        # 观测钩子（默认 None，生产不设置）：请求获得闸口、进入业务逻辑前回调，
        # 测试用它在确定性时点挂住某个请求，模拟「已开始办理、尚未办完」。
        self.on_gate_acquired = None
        # 入队观测钩子（默认 None）：票进入队列后、阻塞等待前回调，
        # 测试用它确定性同步两个线程的入队先后，不依赖 OS 线程调度。
        self.on_enqueue = None

    def pause(self) -> None:
        """暂停放行：已在队请求保持等待，新请求只入队。"""
        with self._cond:
            self._paused = True

    def resume(self) -> None:
        """恢复放行并唤醒所有等待者重新评估。"""
        with self._cond:
            self._paused = False
            self._cond.notify_all()

    def _self_runnable(self, ticket: _Ticket) -> bool:
        """种类自身的可办性：止兑永远可办；领条遇同单止兑即让路。"""
        if ticket.kind == KIND_STOP:
            return True
        return self._stop_present.get(ticket.order_no, 0) == 0

    def _runnable(self, ticket: _Ticket) -> bool:
        """完整可办条件：未暂停、自身可办，且前方没有「等待中且可办」的前序请求。

        已 started 的前序请求正在业务事务里办理，不再阻挡后续请求开始——
        它们之间的先后由 SQLite BEGIN IMMEDIATE 写锁自然保证。
        """
        if self._paused:
            return False
        if not self._self_runnable(ticket):
            return False
        for earlier in self._tickets:
            if earlier is ticket:
                break
            if not earlier.started and self._self_runnable(earlier):
                return False
        return True

    def acquire(self, kind: str, order_no: str) -> _Ticket:
        """入队并阻塞，直到轮到本请求开始办理，返回持有位次（务必 release）。"""
        with self._cond:
            self._seq += 1
            ticket = _Ticket(seq=self._seq, kind=kind, order_no=order_no, _queue=self)
            self._tickets.append(ticket)
            if kind == KIND_STOP:
                self._stop_present[order_no] = self._stop_present.get(order_no, 0) + 1
            if self.on_enqueue is not None:
                self.on_enqueue(kind, order_no)
            while not self._runnable(ticket):
                self._cond.wait()
            ticket.started = True
            if self.on_gate_acquired is not None:
                self.on_gate_acquired(kind, order_no)
            return ticket

    def _remove(self, ticket: _Ticket) -> None:
        with self._cond:
            if ticket not in self._tickets:
                return
            self._tickets.remove(ticket)
            if ticket.kind == KIND_STOP:
                remaining = self._stop_present.get(ticket.order_no, 0) - 1
                if remaining <= 0:
                    self._stop_present.pop(ticket.order_no, None)
                else:
                    self._stop_present[ticket.order_no] = remaining
            # 唤醒等待者，由各自重新按 FIFO 评估可办理性
            self._cond.notify_all()

    @contextmanager
    def gate(self, kind: str, order_no: str):
        """路由层用法：with queue.gate(kind, order_no): 调原业务逻辑。"""
        ticket = self.acquire(kind, order_no)
        try:
            yield ticket
        finally:
            ticket.release()

    def waiting_count(self) -> int:
        """仍在队列中等待「开始办理」的请求数（不含已开始办理中的，测试/观测用）。"""
        with self._cond:
            return sum(1 for t in self._tickets if not t.started)


# 进程内单例：单 worker 多线程下所有请求共享同一顺序闸
request_queue = RequestQueue()
