"""副本回放：按提交顺序逐提交回放 ``commit_events``，覆盖、读索引与进度同事务落盘。

副本是回放出来的只读镜像，数据源是主库的统一回放流 ``commit_events``
（不读工单明细、不解析变更日志的业务表结构）。

失败/重启语义：
- 每个提交在一个副本事务内完成覆盖统计变更 + read_index 变更 + progress 推进，
  提交前崩溃整个事务回滚，重启后从 ``replica_progress.last_seq`` 之后接续；
- 故障注入（replica_fault 表）在目标提交的事务开启前抛 ``ReplayFault``，
  该提交及之后的提交本次都不应用；清除故障后再次推进即从断点继续。
"""
from __future__ import annotations

import sqlite3

from . import coverage
from .primary import current_primary_seq


class ReplayFault(Exception):
    def __init__(self, seq: int):
        self.seq = seq
        super().__init__(f"注入故障：回放提交 {seq} 前中断")


def replica_last_seq(conn: sqlite3.Connection) -> int:
    return int(
        conn.execute("SELECT last_seq FROM replica_progress WHERE id = 1").fetchone()["last_seq"]
    )


def get_fault_seq(conn: sqlite3.Connection) -> int | None:
    row = conn.execute("SELECT fault_seq FROM replica_fault WHERE id = 1").fetchone()
    return None if row is None else int(row["fault_seq"])


def set_fault_seq(conn: sqlite3.Connection, seq: int | None) -> None:
    with conn:
        conn.execute("DELETE FROM replica_fault WHERE id = 1")
        if seq is not None:
            conn.execute(
                "INSERT INTO replica_fault (id, fault_seq) VALUES (1, ?)", (seq,)
            )


def _apply_commit(replica: sqlite3.Connection, events: list[sqlite3.Row], seq: int) -> None:
    """在调用方事务内回放单个提交的全部事件。"""
    for ev in events:
        kind = ev["kind"]
        team_id = int(ev["team_id"])

        if kind in ("issue", "return"):
            # 覆盖与进度一起落盘：签发 +1、交回 -1
            delta = 1 if kind == "issue" else -1
            coverage.add_coverage(
                replica,
                "coverage_replica",
                team_id,
                int(ev["device_start"]),
                int(ev["device_end"]),
                delta=delta,
            )
        elif kind == "batch":
            device_id = int(ev["device_id"])
            op = ev["op"]
            if op == "revoke":
                # 撤销标记：删有效状态，以 NULL + is_revoked=1 留痕
                replica.execute(
                    "INSERT INTO read_index (device_id, status, is_revoked, updated_seq) "
                    "VALUES (?, NULL, 1, ?) "
                    "ON CONFLICT(device_id) DO UPDATE SET status = NULL, is_revoked = 1, "
                    "updated_seq = excluded.updated_seq",
                    (device_id, seq),
                )
            else:
                replica.execute(
                    "INSERT INTO read_index (device_id, status, is_revoked, updated_seq) "
                    "VALUES (?, ?, 0, ?) "
                    "ON CONFLICT(device_id) DO UPDATE SET status = excluded.status, "
                    "is_revoked = 0, updated_seq = excluded.updated_seq",
                    (device_id, ev["new_status"], seq),
                )
        else:  # pragma: no cover - DDL CHECK 已约束
            raise RuntimeError(f"未知提交事件类型 {kind!r}")

    replica.execute(
        "UPDATE replica_progress SET last_seq = ? WHERE id = 1", (seq,)
    )


def advance(
    primary: sqlite3.Connection,
    replica: sqlite3.Connection,
    max_commits: int,
) -> list[int]:
    """手动推进副本，返回本次完整应用的提交号列表；遇注入故障抛 ReplayFault。"""
    applied: list[int] = []
    primary_head = current_primary_seq(primary)

    for _ in range(max_commits):
        last = replica_last_seq(replica)
        next_seq = last + 1
        if next_seq > primary_head:
            break

        fault = get_fault_seq(replica)
        if fault is not None and next_seq == fault:
            raise ReplayFault(next_seq)

        events = primary.execute(
            "SELECT id, seq, kind, team_id, ticket_no, device_start, device_end, "
            "device_id, op, new_status FROM commit_events WHERE seq = ? ORDER BY id",
            (next_seq,),
        ).fetchall()
        if not events:  # 主库声称有该提交却没有事件，属于数据损坏，拒绝推进
            raise RuntimeError(f"主库 commit_events 缺少提交 {next_seq} 的事件记录")

        with replica:  # 覆盖、读索引与进度同一事务落盘
            _apply_commit(replica, events, next_seq)
        applied.append(next_seq)

    return applied


def pending_commits(primary: sqlite3.Connection, replica: sqlite3.Connection) -> list[int]:
    head = current_primary_seq(primary)
    last = replica_last_seq(replica)
    return list(range(last + 1, head + 1))
