"""HTTP 端到端：走完整 FastAPI 路由，验证 /docs 暴露的全部接口行为与状态码。"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import app


@pytest.fixture()
def client(app_state):
    with TestClient(app) as c:
        yield c


def test_full_ticket_batch_query_flow(client):
    # 1) 签发两张单（班组1 重叠区间 + 班组2 异组区间）
    r = client.post("/tickets/issue", json={
        "team_id": 1, "device_start": 1, "device_end": 10})
    assert r.status_code == 200
    body = r.json()
    assert (body["seq"], body["ticket_no"]) == (1, 1)
    r = client.post("/tickets/issue", json={
        "team_id": 2, "device_start": 5, "device_end": 15})
    assert r.json()["seq"] == 2

    # 2) 班组1 批写本组覆盖设备
    r = client.post("/maintenance/batch", json={
        "team_id": 1,
        "items": [{"device_id": 1, "op": "register", "new_status": "maintenance"}]})
    assert r.status_code == 200 and r.json()["seq"] == 3

    # 3) 班组3 无工单写重叠设备 -> 整批拦截，不发提交号
    r = client.post("/maintenance/batch", json={
        "team_id": 3,
        "items": [{"device_id": 8, "op": "register", "new_status": "in_service"}]})
    assert r.status_code == 200
    blocked = r.json()
    assert blocked["seq"] == 0 and blocked["written_count"] == 0
    assert len(blocked["blocked"]) == 1
    assert blocked["blocked"][0]["reason"] == "foreign_coverage"

    # 4) 无工单无他组 -> 照常写
    r = client.post("/maintenance/batch", json={
        "team_id": 3,
        "items": [{"device_id": 99, "op": "register", "new_status": "overhaul"}]})
    assert r.json()["written_count"] == 1

    # 5) 交回 + 重复交回
    r = client.post("/tickets/return", json={"ticket_no": 1})
    assert r.status_code == 200 and r.json()["already_returned"] is False
    r = client.post("/tickets/return", json={"ticket_no": 1, "team_id": 1})
    assert r.json()["already_returned"] is True and r.json()["coverage_touched"] == 0

    # 6) 副本落后查询走主库快照
    r = client.post("/query", json={
        "team_id": 2, "device_ids": [1, 8, 99, 500], "min_commit": 1,
        "main_read_cap": 100, "coverage_read_cap": 100})
    assert r.status_code == 200
    assert r.json()["served_from"] == "primary_snapshot"

    # 7) 非法状态前提 409，且不发提交号
    head = client.get("/replica/status").json()["primary_seq"]
    r = client.post("/maintenance/batch", json={
        "team_id": 1,
        "items": [{"device_id": 1, "op": "register", "new_status": "overhaul"}]})
    assert r.status_code == 409
    assert client.get("/replica/status").json()["primary_seq"] == head


def test_ticket_return_errors(client):
    client.post("/tickets/issue", json={
        "team_id": 1, "device_start": 1, "device_end": 10})
    assert client.post("/tickets/return", json={"ticket_no": 999}).status_code == 404
    r = client.post("/tickets/return", json={"ticket_no": 1, "team_id": 2})
    assert r.status_code == 409


def test_query_quota_and_stale_http_codes(client):
    client.post("/tickets/issue", json={
        "team_id": 1, "device_start": 1, "device_end": 10})
    # 覆盖额度 0 -> 400 quota_exceeded
    r = client.post("/query", json={
        "team_id": 1, "device_ids": [1], "min_commit": 1,
        "main_read_cap": 100, "coverage_read_cap": 0})
    assert r.status_code == 400 and r.json()["detail"]["error"] == "quota_exceeded"
    # 主库落后于 min_commit -> 409
    r = client.post("/query", json={
        "team_id": 1, "device_ids": [1], "min_commit": 50,
        "main_read_cap": 100, "coverage_read_cap": 100})
    assert r.status_code == 409


def test_fault_endpoint_blocks_and_clears(client):
    client.post("/tickets/issue", json={
        "team_id": 1, "device_start": 1, "device_end": 10})
    client.post("/tickets/issue", json={
        "team_id": 1, "device_start": 20, "device_end": 30})
    client.post("/replica/fault", json={"seq": 2})

    r = client.post("/replica/advance", json={"max_commits": 10})
    assert r.status_code == 409 and "2" in r.json()["detail"]
    assert client.get("/replica/status").json()["replica_seq"] == 1

    assert client.delete("/replica/fault").json()["cleared"] is True
    r = client.post("/replica/advance", json={"max_commits": 10})
    assert r.status_code == 200 and r.json()["applied_commits"] == [2]


def test_validation_rejects_bad_interval_and_over_32_devices(client):
    # 下界 > 上界 -> 422
    r = client.post("/tickets/issue", json={
        "team_id": 1, "device_start": 10, "device_end": 1})
    assert r.status_code == 422
    # 设备号越界 -> 422
    r = client.post("/tickets/issue", json={
        "team_id": 1, "device_start": 1, "device_end": 1_048_577})
    assert r.status_code == 422
    # 查询设备数 > 32 -> 422
    r = client.post("/query", json={
        "team_id": 1, "device_ids": list(range(1, 34)), "min_commit": 1,
        "main_read_cap": 1000, "coverage_read_cap": 1000})
    assert r.status_code == 422


def test_coverage_touch_limit_returns_400(client, monkeypatch):
    from app import coverage
    # 预置若干离散段后，把单次改动上限调到 2，下一次签发必然超限回滚
    for k in range(5):
        client.post("/tickets/issue", json={
            "team_id": 1, "device_start": 10 * k + 1, "device_end": 10 * k + 1})
    monkeypatch.setattr(coverage, "MAX_COVERAGE_TOUCHED_PER_ORDER", 2)
    r = client.post("/tickets/issue", json={
        "team_id": 1, "device_start": 1, "device_end": 60})
    assert r.status_code == 400
    assert r.json()["detail"]["error"] == "coverage_touch_limit"
    # 回滚后提交号不增加
    assert client.get("/replica/status").json()["primary_seq"] == 5


def test_coverage_endpoint_lists_segments(client):
    client.post("/tickets/issue", json={
        "team_id": 1, "device_start": 1, "device_end": 10})
    r = client.get("/coverage")
    assert r.status_code == 200
    rows = r.json()["rows"]
    assert rows and rows[0]["team_id"] == 1
    # 副本尚未回放时副本覆盖为空
    assert client.get("/coverage", params={"source": "replica"}).json()["rows"] == []
