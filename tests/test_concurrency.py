"""并发冒烟：签单/交回/批写/查询/回放并发执行，提交序列与计量必须始终自洽。"""
from __future__ import annotations

import threading

from fastapi.testclient import TestClient

from app.main import app


def test_concurrent_mixed_requests(app_state):
    client = TestClient(app)
    errors: list[Exception] = []

    # 先给班组 1/2 各铺一张覆盖单，保证后续批写大多有本组资格
    assert client.post("/tickets/issue", json={
        "team_id": 1, "device_start": 1, "device_end": 500}).status_code == 200
    assert client.post("/tickets/issue", json={
        "team_id": 2, "device_start": 1, "device_end": 500}).status_code == 200

    def ticket_writer() -> None:
        try:
            for k in range(20):
                r = client.post("/tickets/issue", json={
                    "team_id": 1 + (k % 3),
                    "device_start": 1 + k, "device_end": 100 + k})
                assert r.status_code == 200
                ticket_no = r.json()["ticket_no"]
                # 一半立即交回（含重复交回）
                if k % 2 == 0:
                    assert client.post("/tickets/return",
                                       json={"ticket_no": ticket_no}).status_code == 200
                    again = client.post("/tickets/return",
                                        json={"ticket_no": ticket_no})
                    assert again.json()["already_returned"] is True
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    def batch_writer() -> None:
        try:
            for k in range(30):
                team = 1 + (k % 2)
                r = client.post("/maintenance/batch", json={
                    "team_id": team,
                    "items": [{
                        "device_id": 1 + (k % 400),
                        "op": "register" if k % 3 else "correct",
                        "new_status": "maintenance",
                    }]})
                # 200（放行或整批被拦都正常返回 200）；状态前提不符是 409
                assert r.status_code in (200, 409)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    def advancer() -> None:
        try:
            for _ in range(15):
                r = client.post("/replica/advance", json={"max_commits": 2})
                assert r.status_code in (200, 409)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    def reader() -> None:
        try:
            for _ in range(40):
                r = client.post("/query", json={
                    "team_id": 1, "device_ids": [1, 2, 100, 300, 499],
                    "min_commit": 1,
                    "main_read_cap": 1000, "coverage_read_cap": 1000})
                assert r.status_code == 200
                body = r.json()
                # 计量恒等式：每台至少一次状态探查与一次覆盖探查（未命中也计）
                assert body["main_reads"] == 5
                assert body["coverage_reads"] >= 5
                assert len(body["results"]) == 5
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=t) for t in
               (ticket_writer, batch_writer, advancer, reader, reader)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []

    # 收尾：追平副本，两条读源对同一时点的结果应一致
    client.post("/replica/advance", json={"max_commits": 1000})
    status = client.get("/replica/status").json()
    assert status["replica_seq"] == status["primary_seq"]
    r = client.post("/query", json={
        "team_id": 1, "device_ids": [1, 2, 100, 300, 499], "min_commit": 1,
        "main_read_cap": 1000, "coverage_read_cap": 1000})
    assert r.json()["served_from"] == "replica_snapshot"
