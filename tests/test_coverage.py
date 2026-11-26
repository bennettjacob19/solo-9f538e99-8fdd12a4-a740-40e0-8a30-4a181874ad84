"""覆盖统计段运算的属性/边界测试：规范段不变量、往返一致性、设备号边界。"""
from __future__ import annotations

import random

import pytest

from app import coverage
from app.models import DEVICE_MAX
from app.primary import issue_ticket, return_ticket


def _all_segments(conn, table="coverage", team_id=None):
    return [(int(r["team_id"]), int(r["device_start"]), int(r["device_end"]),
             int(r["ticket_count"]))
            for r in coverage.list_team_coverage(conn, table, team_id)]


def _assert_canonical(conn, table="coverage"):
    """规范段不变量：同班组段互不重叠、不相邻同计数、计数为正、设备号合法。"""
    rows = _all_segments(conn, table)
    by_team: dict[int, list] = {}
    for team, lo, hi, cnt in rows:
        assert DEVICE_MAX >= hi >= lo >= 1
        assert cnt > 0
        by_team.setdefault(team, []).append((lo, hi, cnt))
    for team, segs in by_team.items():
        segs.sort()
        for (l1, h1, c1), (l2, h2, c2) in zip(segs, segs[1:]):
            assert h1 < l2, f"班组{team} 段重叠"
            assert not (h1 + 1 == l2 and c1 == c2), f"班组{team} 存在可合并的相邻同计数段"


def _count_at(conn, table, team_id, device):
    rows = coverage.probe_device(conn, table, team_id, device)
    return sum(int(r["ticket_count"]) for r in rows)


def test_canonical_invariant_under_random_issue_return(app_state):
    p = app_state.primary
    rng = random.Random(20261126)
    live = []  # (ticket_no, team, start, end)
    for _ in range(120):
        team = rng.randint(1, 4)
        start = rng.randint(1, 200)
        end = rng.randint(start, min(200, start + rng.randint(0, 40)))
        t = issue_ticket(p, team, start, end)
        live.append((t.ticket_no, team, start, end))
        _assert_canonical(p)

    # 随机交回一半，逐次核对规范不变量与逐设备计数
    rng.shuffle(live)
    for ticket_no, team, start, end in live[:60]:
        return_ticket(p, ticket_no, team)
        _assert_canonical(p)

    # 逐设备用朴素方法（对有效单求和）核对段表计数
    outstanding = {t[0] for t in live} - {t[0] for t in live[:60]}
    tickets = {int(r["ticket_no"]): (int(r["team_id"]), int(r["device_start"]),
                                     int(r["device_end"]))
               for r in p.execute("SELECT ticket_no,team_id,device_start,device_end FROM tickets")}
    for device in range(1, 201):
        for team in range(1, 5):
            expect = sum(1 for no in outstanding
                         if no in tickets and tickets[no][0] == team
                         and tickets[no][1] <= device <= tickets[no][2])
            assert _count_at(p, "coverage", team, device) == expect, (device, team)


def test_full_device_range_boundary(app_state):
    p = app_state.primary
    # 触及 1 与 1048576 两端的整段签单 + 交回
    t = issue_ticket(p, 1, 1, DEVICE_MAX)
    assert _all_segments(p, team_id=1) == [(1, 1, DEVICE_MAX, 1)]
    issue_ticket(p, 1, DEVICE_MAX, DEVICE_MAX)  # 端点叠加
    assert _count_at(p, "coverage", 1, DEVICE_MAX) == 2
    return_ticket(p, t.ticket_no, 1)
    _assert_canonical(p)
    # 只剩第二张端点单
    assert _all_segments(p, team_id=1) == [(1, DEVICE_MAX, DEVICE_MAX, 1)]


def test_issue_then_return_returns_to_empty(app_state):
    p = app_state.primary
    tickets = []
    for k in range(10):
        tickets.append(issue_ticket(p, 5, 10 * k + 1, 10 * k + 5).ticket_no)
    for no in tickets:
        return_ticket(p, no, 5)
    assert _all_segments(p, team_id=5) == []  # 全部交回后无残留段


def test_teams_are_independent(app_state):
    p = app_state.primary
    issue_ticket(p, 1, 1, 100)
    issue_ticket(p, 2, 1, 100)
    issue_ticket(p, 3, 50, 150)
    _assert_canonical(p)
    # 同设备、不同班组各自独立计数
    assert _count_at(p, "coverage", 1, 60) == 1
    assert _count_at(p, "coverage", 2, 60) == 1
    assert _count_at(p, "coverage", 3, 60) == 1
    # 撤销班组2不影响班组1/3
    t2 = int(p.execute(
        "SELECT ticket_no FROM tickets WHERE team_id=2").fetchone()["ticket_no"])
    return_ticket(p, t2, 2)
    assert _count_at(p, "coverage", 1, 60) == 1
    assert _count_at(p, "coverage", 2, 60) == 0
    assert _count_at(p, "coverage", 3, 60) == 1


def test_touch_limit_constant_is_84_and_probe_limit_42():
    """题目硬编码限额：84 条覆盖改动 / 每台 42 条探查。"""
    from app.models import MAX_COVERAGE_TOUCHED_PER_ORDER, MAX_COVERAGE_PROBES_PER_DEVICE
    assert MAX_COVERAGE_TOUCHED_PER_ORDER == 84
    assert MAX_COVERAGE_PROBES_PER_DEVICE == 42


def test_replica_uses_same_segment_arithmetic(app_state):
    """副本回放复用同一套段运算，落盘后同样满足规范不变量。"""
    from app import replay
    p, r = app_state.primary, app_state.replica
    rng = random.Random(7)
    issued = []
    for _ in range(40):
        team = rng.randint(1, 3)
        lo = rng.randint(1, 100)
        hi = rng.randint(lo, lo + 20)
        issued.append(issue_ticket(p, team, lo, hi).ticket_no)
    for no in issued[:15]:
        team = int(p.execute(
            "SELECT team_id FROM tickets WHERE ticket_no=?", (no,)).fetchone()["team_id"])
        return_ticket(p, no, team)
    replay.advance(p, r, 1000)
    _assert_canonical(r, "coverage_replica")
