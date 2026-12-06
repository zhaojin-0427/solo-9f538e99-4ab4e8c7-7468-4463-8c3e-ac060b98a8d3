"""并发测试：BEGIN IMMEDIATE + 部分唯一索引下，同单不会发出两张有效付钞条。"""
from __future__ import annotations

import threading

from fastapi.testclient import TestClient

from app.main import app


def test_concurrent_slip_issue_only_one_wins(client):
    order_no = client.post(
        "/cashier/orders", json={"stall_no": "C-9", "collected_yuan": "200.00"}
    ).json()["order_no"]

    successes: list[str] = []
    failures: list[int] = []
    barrier = threading.Barrier(8)
    lock = threading.Lock()

    def worker():
        local = TestClient(app)
        barrier.wait()  # 尽量让 8 个请求同时打进来
        resp = local.post("/payer/slips", params={"order_no": order_no})
        with lock:
            if resp.status_code == 201:
                successes.append(resp.json()["slip_no"])
            else:
                failures.append(resp.status_code)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(successes) == 1, f"应只发出一张有效条，实际 {successes}"
    assert len(failures) == 7
    body = client.get(f"/orders/{order_no}").json()
    assert body["active_slip"]["slip_no"] == successes[0]
