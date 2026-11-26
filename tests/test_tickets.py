"""工单签发/交回：提交序列、工单号、覆盖统计段运算、幂等交回与 84 条上限。"""
from __future__ import annotations

import pytest

from app import coverage
from app.primary import (
    TeamMismatchError,
    TicketNotFoundError,
    current_primary_seq,
    issue_ticket,
    return_ticket,
)


def _segments(conn, table="coverage", team_id: int | None = None):
    rows = coverage.list_team_coverage(conn, table, team_id)
    return [(int(r["team_id"]), int(r["device_start"]), int(r["device_end"]),
             int(r["ticket_count"])) for r in rows]


def test_issue_returns_seq_and_ticket_no_and_writes_coverage(app_state):
    p = app_state.primary
    r1 = issue_ticket(p, team_id=1, start=1, end=10)
    r2 = issue_ticket(p, team_id=1, start=5, end=15)
    assert (r1.seq, r1.ticket_no) == (1, 1)
    assert (r2.seq, r2.ticket_no) == (2, 2)
    assert current_primary_seq(p) == 2
    # 同班组重叠区间：1-4 计数1、5-10 计数2、11-15 计数1
    assert _segments(p, team_id=1) == [(1, 1, 4, 1), (1, 5, 10, 2), (1, 11, 15, 1)]


def test_issue_does_not_touch_devices_or_log(app_state):
    """签发只动工单与覆盖统计：不写设备状态、不写变更日志、不扫其他工单。"""
    p = app_state.primary
    issue_ticket(p, 1, 100, 200)
    assert p.execute("SELECT COUNT(*) FROM main_state").fetchone()[0] == 0
    assert p.execute("SELECT COUNT(*) FROM change_log").fetchone()[0] == 0
    # 他组覆盖不受影响
    issue_ticket(p, 2, 150, 160)
    assert _segments(p, team_id=1) == [(1, 100, 200, 1)]
    assert _segments(p, team_id=2) == [(2, 150, 160, 1)]


def test_return_decrements_coverage_and_consumes_seq(app_state):
    p = app_state.primary
    t = issue_ticket(p, 1, 1, 10)
    issue_ticket(p, 1, 5, 15)  # 1-4:1, 5-10:2, 11-15:1
    ret = return_ticket(p, t.ticket_no, None)
    assert ret.already_returned is False
    assert ret.seq == 3  # 有效交回占一个提交号
    # 第一张单[1,10]交回：[1,4] 归零消失；[5,10] 由2降到1，与区间外[11,15]相邻
    # 同计数，合并成一张连续段 [5,15]=1（只剩第二张单 B）
    assert _segments(p, team_id=1) == [(1, 5, 15, 1)]
    assert current_primary_seq(p) == 3


def test_duplicate_return_is_idempotent(app_state):
    p = app_state.primary
    t = issue_ticket(p, 1, 1, 10)
    first = return_ticket(p, t.ticket_no, None)
    head_before = current_primary_seq(p)
    cov_before = _segments(p)

    again = return_ticket(p, t.ticket_no, 1)
    assert again.already_returned is True
    assert again.seq == first.seq  # 回传原有效交回提交号
    assert again.coverage_touched == 0
    # 不占提交号、不改覆盖、不影响其他单
    assert current_primary_seq(p) == head_before
    assert _segments(p) == cov_before

    # 后续另一个单的交回仍正常
    t2 = issue_ticket(p, 2, 50, 60)
    r2 = return_ticket(p, t2.ticket_no, None)
    assert r2.already_returned is False and r2.seq == head_before + 2


def test_return_unknown_ticket_404_and_team_mismatch(app_state):
    p = app_state.primary
    t = issue_ticket(p, 1, 1, 10)
    with pytest.raises(TicketNotFoundError):
        return_ticket(p, 999, None)
    with pytest.raises(TeamMismatchError):
        return_ticket(p, t.ticket_no, 2)
    # 班组不符没有产生任何提交
    assert current_primary_seq(p) == 1


def test_issue_rolls_back_when_coverage_touch_exceeds_84(app_state, monkeypatch):
    """覆盖改动超 84：整笔签单回滚，提交号与工单号都不发出去。"""
    p = app_state.primary
    # 构造 43 个互不相邻的班组1段（每个段间隔空隙），再用一个大区间一次性相交
    for k in range(43):
        issue_ticket(p, 1, start=10 * k + 1, end=10 * k + 1)
    head_before = current_primary_seq(p)

    # 强行把上限调小到 3，使下一次签发必然超限回滚
    monkeypatch.setattr("app.coverage.MAX_COVERAGE_TOUCHED_PER_ORDER", 3)
    with pytest.raises(coverage.CoverageTouchLimit):
        issue_ticket(p, 1, start=1, end=430)
    # 回滚：提交号不增加、工单号不增加、覆盖不变
    assert current_primary_seq(p) == head_before
    assert p.execute("SELECT next_no FROM ticket_seq WHERE id=1").fetchone()[0] == 44
    assert len(_segments(p, team_id=1)) == 43


def test_touch_count_is_physical_rows_and_under_84_in_normal_use(app_state):
    """常规交错签退的覆盖改动条数始终是受控的物理行数（<=84）。"""
    p = app_state.primary
    touched = []
    # 交替重叠/相邻/包含的签单，制造大量切段
    for k in range(20):
        touched.append(issue_ticket(p, 7, start=1 + k, end=50 - k).coverage_touched)
    for t in touched:
        assert 1 <= t <= coverage.MAX_COVERAGE_TOUCHED_PER_ORDER
