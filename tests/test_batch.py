"""批写：覆盖资格、异组拦截整批不写、无工单照常写、实读写计数与状态前提。"""
from __future__ import annotations

import pytest

from app.models import BatchItem
from app.primary import (
    StaleOperationError,
    apply_batch,
    current_primary_seq,
    issue_ticket,
    return_ticket,
)


def _b(device_id: int, op: str, status: str | None = None) -> BatchItem:
    return BatchItem(device_id=device_id, op=op, new_status=status)


def _state(conn):
    return {r["device_id"]: r["status"] for r in conn.execute(
        "SELECT device_id, status FROM main_state")}


def test_own_coverage_allows_write_and_returns_counts(app_state):
    p = app_state.primary
    issue_ticket(p, 1, 1, 10)  # seq1
    resp = apply_batch(p, 1, [
        _b(1, "register", "maintenance"),
        _b(2, "register", "in_service"),
    ])
    assert resp.seq == 2 and resp.written_count == 2 and resp.blocked == []
    # 每台 1 条本组覆盖探查（命中 1 行），状态探查 2 次，写 2 条
    assert resp.total_coverage_reads == 2
    assert resp.total_state_reads == 2
    assert resp.total_writes == 2
    assert (resp.team_coverage_reads, resp.team_state_reads, resp.team_writes) == (2, 2, 2)
    assert _state(p) == {1: "maintenance", 2: "in_service"}


def test_no_ticket_writes_normally_when_no_foreign_coverage(app_state):
    """无工单照常写：本组无覆盖、也没有他组覆盖 -> 放行。"""
    p = app_state.primary
    resp = apply_batch(p, 9, [_b(77, "register", "overhaul")])
    assert resp.seq == 1 and resp.written_count == 1 and resp.blocked == []
    # 未命中也计 1 次覆盖探查
    assert resp.total_coverage_reads == 1
    assert _state(p) == {77: "overhaul"}


def test_foreign_coverage_blocks_and_batch_writes_nothing(app_state):
    p = app_state.primary
    issue_ticket(p, 1, 1, 20)   # 班组1 覆盖 1-20
    issue_ticket(p, 2, 30, 40)
    head_before = current_primary_seq(p)

    # 班组3 对 9（班组1覆盖）、35（班组2覆盖）无本组工单 -> 两台都被拦
    resp = apply_batch(p, 3, [
        _b(9, "register", "maintenance"),
        _b(35, "register", "in_service"),
        _b(99, "register", "overhaul"),  # 无任何覆盖，本可放行
    ])
    # 遇拦整批不写日志、不发提交号
    assert resp.seq == 0 and resp.written_count == 0 and resp.total_writes == 0
    assert {b.device_id for b in resp.blocked} == {9, 35}
    assert all(b.reason == "foreign_coverage" for b in resp.blocked)
    owners = {b.device_id: b.blocking_team_id for b in resp.blocked}
    assert owners == {9: 1, 35: 2}
    # 全部被拦设备都要列出，99 不在列
    assert 99 not in {b.device_id for b in resp.blocked}
    # 整批零写入、提交号不前进、日志为空
    assert _state(p) == {}
    assert current_primary_seq(p) == head_before
    assert p.execute("SELECT COUNT(*) FROM change_log").fetchone()[0] == 0
    # 仍返回实读覆盖数（3 台各探查 1 次；9/35 命中 1 行，99 未命中计 1）
    assert resp.total_coverage_reads == 3
    assert resp.total_state_reads == 0


def test_own_ticket_overrides_foreign_overlap(app_state):
    """覆盖单须全归提交班组才放行的反面：本组自己有覆盖时，即使他组也重叠仍放行。"""
    p = app_state.primary
    issue_ticket(p, 1, 1, 10)
    issue_ticket(p, 2, 5, 15)  # 5-10 异组重叠
    # 班组1 在 8 上有自己的有效工单 -> 放行
    resp = apply_batch(p, 1, [_b(8, "register", "maintenance")])
    assert resp.blocked == [] and resp.seq == 3
    # 班组2 在 8 上也有自己的工单 -> 同样放行
    resp2 = apply_batch(p, 2, [_b(8, "correct", "overhaul")])
    assert resp2.blocked == [] and resp2.written_count == 1


def test_returned_ticket_no_longer_covers(app_state):
    """交回后覆盖统计下降，原区间在无他组覆盖时恢复“无工单照常写”的资格判定。"""
    p = app_state.primary
    t = issue_ticket(p, 1, 1, 10)
    return_ticket(p, t.ticket_no, None)
    # 班组1 已无有效覆盖；班组3 来写 5：没有他组覆盖 -> 无工单照常写
    resp = apply_batch(p, 3, [_b(5, "register", "maintenance")])
    assert resp.blocked == [] and resp.written_count == 1


def test_blocked_batch_does_not_consume_seq_even_with_valid_items(app_state):
    p = app_state.primary
    issue_ticket(p, 1, 1, 5)
    head_before = current_primary_seq(p)
    resp = apply_batch(p, 2, [
        _b(50, "register", "maintenance"),  # 可写
        _b(3, "register", "in_service"),    # 被班组1拦
    ])
    assert resp.seq == 0
    assert current_primary_seq(p) == head_before
    assert _state(p) == {}


def test_state_preconditions_still_enforced(app_state):
    p = app_state.primary
    apply_batch(p, 1, [_b(7, "register", "maintenance")])
    with pytest.raises(StaleOperationError):
        apply_batch(p, 1, [_b(7, "register", "overhaul")])  # 重复登记
    with pytest.raises(StaleOperationError):
        apply_batch(p, 1, [_b(8, "correct", "overhaul")])   # 更正未登记
    with pytest.raises(StaleOperationError):
        apply_batch(p, 1, [_b(8, "revoke")])                 # 撤销未登记
    # 前提失败整批回滚，不发提交号（seq 停在 1）
    assert current_primary_seq(p) == 1


def test_revoke_deletes_state_but_keeps_log(app_state):
    p = app_state.primary
    apply_batch(p, 1, [_b(7, "register", "maintenance")])
    apply_batch(p, 1, [_b(7, "revoke")])
    assert p.execute("SELECT 1 FROM main_state WHERE device_id=7").fetchall() == []
    ops = [r[0] for r in p.execute(
        "SELECT op FROM change_log WHERE device_id=7 ORDER BY id")]
    assert ops == ["register", "revoke"]


def test_probe_count_per_device_capped_at_42(app_state, monkeypatch):
    """每台设备覆盖探查超过 42 条硬上限 -> CoverageProbeLimit。"""
    from app import coverage

    p = app_state.primary
    # 用不同班组在同一设备上各落一段（跨组探查能读到多行）
    for team in range(1, 45):
        issue_ticket(p, team, 100, 100)
    monkeypatch.setattr(coverage, "MAX_COVERAGE_PROBES_PER_DEVICE", 42)
    with pytest.raises(coverage.CoverageProbeLimit) as ei:
        apply_batch(p, 99, [_b(100, "register", "maintenance")])
    assert ei.value.device_id == 100 and ei.value.probes == 44
