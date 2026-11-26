"""工单回放：按序落盘（覆盖+读索引+进度同事务）、故障中断接续、重开后续接。"""
from __future__ import annotations

import pytest

from app.config import get_paths
from app.db import init_replica
from app.models import BatchItem
from app.primary import apply_batch, issue_ticket, return_ticket
from app import replay


def _b(device_id: int, op: str, status: str | None = None) -> BatchItem:
    return BatchItem(device_id=device_id, op=op, new_status=status)


def _seed(app_state):
    # seq1 班组1 签 1-10；seq2 班组2 签 5-15；seq3 班组1 批写 1、8；
    # seq4 交回 seq1 的单；seq5 班组3 无工单写 99
    t1 = issue_ticket(app_state.primary, 1, 1, 10)
    issue_ticket(app_state.primary, 2, 5, 15)
    apply_batch(app_state.primary, 1, [
        _b(1, "register", "maintenance"), _b(8, "register", "in_service")])
    return_ticket(app_state.primary, t1.ticket_no, None)
    apply_batch(app_state.primary, 3, [_b(99, "register", "overhaul")])


def test_advance_replays_coverage_and_index_in_order(app_state):
    _seed(app_state)
    assert replay.pending_commits(app_state.primary, app_state.replica) == [1, 2, 3, 4, 5]

    assert replay.advance(app_state.primary, app_state.replica, 2) == [1, 2]
    assert replay.replica_last_seq(app_state.replica) == 2
    # 只回放了两张签单：副本覆盖应反映两张叠加单
    cov = [tuple(r) for r in app_state.replica.execute(
        "SELECT team_id,device_start,device_end,ticket_count FROM coverage_replica "
        "ORDER BY team_id,device_start")]
    assert (1, 1, 10, 1) in cov and (2, 5, 15, 1) in cov

    assert replay.advance(app_state.primary, app_state.replica, 10) == [3, 4, 5]
    assert replay.replica_last_seq(app_state.replica) == 5

    # seq4 交回班组1的单后，班组1覆盖应清空；读索引含批写设备
    cov_after = [tuple(r) for r in app_state.replica.execute(
        "SELECT team_id,device_start,device_end,ticket_count FROM coverage_replica")]
    assert not any(r[0] == 1 for r in cov_after)
    idx = {r["device_id"]: (r["status"], r["is_revoked"]) for r in
           app_state.replica.execute("SELECT device_id,status,is_revoked FROM read_index")}
    assert idx == {1: ("maintenance", 0), 8: ("in_service", 0), 99: ("overhaul", 0)}


def test_fault_blocks_commit_and_resumes_after_clear(app_state):
    _seed(app_state)
    replay.advance(app_state.primary, app_state.replica, 2)  # 1,2 完成
    replay.set_fault_seq(app_state.replica, 3)

    with pytest.raises(replay.ReplayFault):
        replay.advance(app_state.primary, app_state.replica, 2)
    assert replay.replica_last_seq(app_state.replica) == 2  # 故障提交未应用

    with pytest.raises(replay.ReplayFault):  # 不清故障再推仍失败
        replay.advance(app_state.primary, app_state.replica, 1)

    replay.set_fault_seq(app_state.replica, None)
    assert replay.advance(app_state.primary, app_state.replica, 10) == [3, 4, 5]
    assert replay.replica_last_seq(app_state.replica) == 5


def test_progress_survives_replica_reopen(app_state):
    _seed(app_state)
    replay.advance(app_state.primary, app_state.replica, 3)
    paths = get_paths()
    app_state.replica.close()

    reopened = init_replica(paths.replica)  # 模拟服务重启
    assert replay.replica_last_seq(reopened) == 3
    assert replay.advance(app_state.primary, reopened, 10) == [4, 5]
    reopened.close()


def test_replica_coverage_matches_primary_after_full_catchup(app_state):
    _seed(app_state)
    replay.advance(app_state.primary, app_state.replica, 100)
    primary_cov = [tuple(r) for r in app_state.primary.execute(
        "SELECT team_id,device_start,device_end,ticket_count FROM coverage "
        "ORDER BY team_id,device_start,device_end")]
    replica_cov = [tuple(r) for r in app_state.replica.execute(
        "SELECT team_id,device_start,device_end,ticket_count FROM coverage_replica "
        "ORDER BY team_id,device_start,device_end")]
    assert replica_cov == primary_cov


def test_revoke_replayed_as_revoked_marker(app_state):
    apply_batch(app_state.primary, 1, [_b(7, "register", "maintenance")])  # seq1
    apply_batch(app_state.primary, 1, [_b(7, "revoke")])                   # seq2
    replay.advance(app_state.primary, app_state.replica, 10)
    row = app_state.replica.execute(
        "SELECT status,is_revoked FROM read_index WHERE device_id=7").fetchone()
    assert row["is_revoked"] == 1 and row["status"] is None
