#!/usr/bin/env python3
"""端到端演练脚本（针对运行中的服务，默认 http://127.0.0.1:8000）。

覆盖需求中的关键场景：
  1. 按班组/设备闭区间签工单 -> 提交号 + 工单号；覆盖统计段合并
  2. 凭单号交回；重复交回幂等（不占提交号、不改覆盖、不影响其他单）
  3. 批写：本组覆盖放行、无工单照常写、异组重叠整批拦截（不写日志、不发提交号）
  4. 全体/班组实读写计数、每台覆盖探查条数（<=42）
  5. /query 两种读源（副本达标读副本 / 落后读本次主库快照）与资格原因
  6. 副本手动回放、故障注入中断 + 清除接续；CLI 崩溃后从最后完整提交接续
"""
from __future__ import annotations

import json
import sys

import httpx

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"


def show(title: str, resp: httpx.Response) -> None:
    print(f"\n=== {title} [{resp.status_code}] ===")
    try:
        print(json.dumps(resp.json(), ensure_ascii=False, indent=2))
    except Exception:
        print(resp.text)


def main() -> int:
    c = httpx.Client(base_url=BASE, timeout=10)

    show("初始副本状态", c.get("/replica/status"))

    # seq1：班组1 签 [1,10]；seq2：班组1 再签 [5,15]（覆盖段切成 1-4 / 5-10 / 11-15）
    show("签发 seq1：班组1 [1,10]", c.post("/tickets/issue", json={
        "team_id": 1, "device_start": 1, "device_end": 10}))
    show("签发 seq2：班组1 [5,15]", c.post("/tickets/issue", json={
        "team_id": 1, "device_start": 5, "device_end": 15}))
    # seq3：班组2 签 [8,20]，与班组1 在 8-15 异组重叠
    t3 = c.post("/tickets/issue", json={
        "team_id": 2, "device_start": 8, "device_end": 20})
    show("签发 seq3：班组2 [8,20]", t3)

    show("主库覆盖统计", c.get("/coverage"))

    # 批写：班组1 写 1（本组覆盖）、30（无工单也无他组 -> 照常写）
    show("批写 seq4：班组1 写 1、30", c.post("/maintenance/batch", json={
        "team_id": 1,
        "items": [
            {"device_id": 1, "op": "register", "new_status": "maintenance"},
            {"device_id": 30, "op": "register", "new_status": "overhaul"},
        ]}))

    # 班组3 无工单，写 9：班组1/2 都覆盖 -> 异组拦截，整批不写、不发提交号
    show("批写被拦：班组3 写 9、10（异组覆盖，整批不写）", c.post("/maintenance/batch", json={
        "team_id": 3,
        "items": [
            {"device_id": 9, "op": "register", "new_status": "maintenance"},
            {"device_id": 10, "op": "register", "new_status": "in_service"},
        ]}))

    # 班组3 写 99：无工单、无他组覆盖 -> 无工单照常写
    show("批写：班组3 写 99（无工单照常写）", c.post("/maintenance/batch", json={
        "team_id": 3,
        "items": [{"device_id": 99, "op": "register", "new_status": "in_service"}]}))

    # 交回 seq1 那张单（ticket_no=1），再重复交回一次
    show("交回 ticket 1", c.post("/tickets/return", json={"ticket_no": 1}))
    show("重复交回 ticket 1（幂等，already_returned=true）",
         c.post("/tickets/return", json={"ticket_no": 1, "team_id": 1}))
    show("交回不存在的单 -> 404", c.post("/tickets/return", json={"ticket_no": 999}))

    # 副本落后时查询：读本次主库快照，不推进副本
    show("资格查询（副本落后 -> primary_snapshot）", c.post("/query", json={
        "team_id": 3, "device_ids": [1, 9, 30, 99, 500],
        "min_commit": 1, "main_read_cap": 100, "coverage_read_cap": 100}))

    show("覆盖限额不足：coverage_read_cap=1 -> 400", c.post("/query", json={
        "team_id": 3, "device_ids": [1, 9, 30],
        "min_commit": 1, "main_read_cap": 100, "coverage_read_cap": 1}))

    # 故障注入 + 回放接续
    show("注入故障 seq=2", c.post("/replica/fault", json={"seq": 2}))
    show("回放：seq1 成功后在 seq2 前 409", c.post("/replica/advance", json={"max_commits": 10}))
    show("故障中副本状态（停在 seq1）", c.get("/replica/status"))
    show("清除故障", c.delete("/replica/fault"))
    show("再次回放：从 seq2 接续到末尾", c.post("/replica/advance", json={"max_commits": 100}))

    show("副本追上后查询（replica_snapshot，资格读副本）", c.post("/query", json={
        "team_id": 1, "device_ids": [1, 9, 30, 99, 500],
        "min_commit": 1, "main_read_cap": 100, "coverage_read_cap": 100}))
    show("副本覆盖统计", c.get("/coverage", params={"source": "replica"}))
    show("最终副本状态", c.get("/replica/status"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
