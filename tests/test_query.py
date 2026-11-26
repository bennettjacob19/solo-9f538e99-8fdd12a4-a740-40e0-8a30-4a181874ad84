"""资格查询：两种读源、资格原因、设备状态、精确计量（未命中也计）与整批限额。"""
from __future__ import annotations

import pytest

from app.models import BatchItem, EligibilityRequest
from app.primary import apply_batch, issue_ticket, return_ticket
from app import replay
from app.query import PrimaryStaleError, QuotaExceeded, execute_query


def _b(device_id: int, op: str, status: str | None = None) -> BatchItem:
    return BatchItem(device_id=device_id, op=op, new_status=status)


def _req(team_id, ids, min_commit=1, main_cap=1000, cov_cap=1000) -> EligibilityRequest:
    return EligibilityRequest(
        team_id=team_id, device_ids=ids, min_commit=min_commit,
        main_read_cap=main_cap, coverage_read_cap=cov_cap,
    )


def _seed(app_state):
    # seq1 班组1 覆盖 1-10；seq2 班组2 覆盖 5-15（5-10 异组重叠）
    issue_ticket(app_state.primary, 1, 1, 10)
    issue_ticket(app_state.primary, 2, 5, 15)
    # seq3 班组1 批写设备 1、8；seq4 班组3 无工单写 99
    apply_batch(app_state.primary, 1, [
        _b(1, "register", "maintenance"), _b(8, "register", "in_service")])
    apply_batch(app_state.primary, 3, [_b(99, "register", "overhaul")])


def test_lagging_reads_primary_snapshot_without_advancing(app_state):
    _seed(app_state)
    assert replay.replica_last_seq(app_state.replica) == 0
    resp = execute_query(app_state.primary, app_state.replica,
                         _req(3, [1, 8, 9, 99, 500], min_commit=4))
    assert resp.served_from == "primary_snapshot"
    assert resp.used_seq == 4  # 本次主库快照提交点
    by_id = {r.device_id: r for r in resp.results}
    # 班组3 无本组覆盖：1/8/9 被他组覆盖 -> foreign_coverage；99/500 无覆盖
    assert by_id[1].reason == "foreign_coverage" and by_id[1].blocking_team_id == 1
    assert by_id[1].registered and by_id[1].status == "maintenance"
    assert by_id[8].blocking_team_id in (1, 2) and by_id[8].eligible is False
    assert by_id[9].reason == "foreign_coverage"
    assert by_id[99].reason == "no_valid_ticket" and by_id[99].registered
    assert by_id[500].reason == "no_valid_ticket" and not by_id[500].registered
    # 未命中也计：5 台状态探查；覆盖探查 1/8/9 命中(各1-2行)、99/500 未命中各计1
    assert resp.main_reads == 5
    assert resp.coverage_reads >= 5
    # 不推进副本
    assert replay.replica_last_seq(app_state.replica) == 0


def test_replica_snapshot_path_when_caught_up(app_state):
    _seed(app_state)
    replay.advance(app_state.primary, app_state.replica, 100)
    resp = execute_query(app_state.primary, app_state.replica,
                         _req(1, [1, 8, 9, 99, 500], min_commit=4))
    assert resp.served_from == "replica_snapshot"
    assert resp.used_seq == 4 and resp.replica_current_seq == 4
    by_id = {r.device_id: r for r in resp.results}
    # 班组1 在 1、8、9 上有本组有效覆盖（9 落在 1-10）
    assert by_id[1].eligible and by_id[1].reason == "own_valid_ticket"
    assert by_id[8].eligible and by_id[8].reason == "own_valid_ticket"
    assert by_id[9].eligible and by_id[9].reason == "own_valid_ticket"
    # 99、500 无覆盖
    assert not by_id[99].eligible and by_id[99].reason == "no_valid_ticket"
    assert by_id[500].reason == "no_valid_ticket"
    assert resp.main_reads == 5  # 每台一次读索引探查，未命中也计


def test_two_paths_give_identical_eligibility_and_state(app_state):
    _seed(app_state)
    ids = [1, 5, 9, 12, 99, 500]
    lagged = execute_query(app_state.primary, app_state.replica,
                           _req(2, ids, min_commit=4))
    replay.advance(app_state.primary, app_state.replica, 100)
    fresh = execute_query(app_state.primary, app_state.replica,
                          _req(2, ids, min_commit=4))
    assert lagged.served_from == "primary_snapshot"
    assert fresh.served_from == "replica_snapshot"
    assert [(r.device_id, r.eligible, r.reason, r.blocking_team_id,
             r.registered, r.status) for r in lagged.results] == \
           [(r.device_id, r.eligible, r.reason, r.blocking_team_id,
             r.registered, r.status) for r in fresh.results]


def test_quota_failure_is_batch_level(app_state):
    _seed(app_state)
    # 状态上限 4 < 5 台 -> 整批 400，不返回部分结果
    with pytest.raises(QuotaExceeded) as ei:
        execute_query(app_state.primary, app_state.replica,
                      _req(1, [1, 2, 3, 4, 5], min_commit=1, main_cap=4))
    assert ei.value.main_reads == 5
    # 覆盖上限 0：任何探查都超限（未命中也计）
    with pytest.raises(QuotaExceeded) as ei:
        execute_query(app_state.primary, app_state.replica,
                      _req(1, [500], min_commit=1, cov_cap=0))
    assert ei.value.coverage_reads == 1


def test_primary_stale_min_commit_rejected(app_state):
    _seed(app_state)
    with pytest.raises(PrimaryStaleError):
        execute_query(app_state.primary, app_state.replica,
                      _req(1, [1], min_commit=99))


def test_returned_ticket_reflected_in_eligibility(app_state):
    issue_ticket(app_state.primary, 1, 1, 10)  # seq1
    t = issue_ticket(app_state.primary, 1, 1, 5)  # seq2 叠加
    return_ticket(app_state.primary, t.ticket_no, None)  # seq3 交回第二张
    resp = execute_query(app_state.primary, app_state.replica,
                         _req(1, [3, 7], min_commit=3))
    # 第一张单仍有效：3、7 仍归本组有效覆盖
    assert all(r.eligible and r.reason == "own_valid_ticket" for r in resp.results)


def test_query_does_not_read_ticket_detail(app_state):
    """批写和查资格只读覆盖统计；直接核对查询不依赖 tickets 表内容。"""
    issue_ticket(app_state.primary, 1, 1, 10)
    # 删除/篡改工单明细不影响覆盖资格判定（资格来自 coverage）
    app_state.primary.execute("DELETE FROM tickets")
    app_state.primary.commit()
    resp = execute_query(app_state.primary, app_state.replica,
                         _req(1, [5], min_commit=1))
    assert resp.results[0].eligible and resp.results[0].reason == "own_valid_ticket"
