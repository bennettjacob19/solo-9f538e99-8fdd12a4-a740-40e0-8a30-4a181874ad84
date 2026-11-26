"""主库写入服务：工单签发、交回，以及凭工单资格的批量登记/更正/撤销。

三类写操作共用 ``commit_seq`` 提交序列，按实际提交顺序生效并返回提交号：

- 签发（issue）：必定占一个提交号，发放工单号；
- 有效交回（return）：占一个提交号；重复交回是幂等的，**不**占提交号、
  **不**改覆盖统计，也不影响其他单；
- 批写（batch）：整批一个事务；任一台设备被异组覆盖拦截则整批不写日志、
  不发提交号。

签发与交回只动工单表和覆盖统计，不扫描设备、不碰变更日志或其他工单；
批写与资格查询不读工单明细，只读覆盖统计。
"""
from __future__ import annotations

import sqlite3

from . import coverage
from .models import BatchItem, BatchResponse, BlockedDevice, IssueResponse, ReturnResponse


class StaleOperationError(Exception):
    """设备当前状态与操作前提不符（重复登记、更正/撤销未登记设备等）。"""


class TicketNotFoundError(Exception):
    """交回的工单号不存在。"""


class TeamMismatchError(Exception):
    """交回时填写的班组号与签发班组不一致。"""


def current_primary_seq(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT next_seq FROM commit_seq WHERE id = 1").fetchone()
    return int(row["next_seq"]) - 1


def _next_commit(conn: sqlite3.Connection) -> int:
    return int(conn.execute("SELECT next_seq FROM commit_seq WHERE id = 1").fetchone()["next_seq"])


def _next_ticket_no(conn: sqlite3.Connection) -> int:
    return int(conn.execute("SELECT next_no FROM ticket_seq WHERE id = 1").fetchone()["next_no"])


# ---------- 工单签发 ----------


def issue_ticket(
    conn: sqlite3.Connection, team_id: int, start: int, end: int
) -> IssueResponse:
    """按班组和设备号闭区间签发写入工单，凭返回的单号交回。"""
    with conn:  # 单事务：覆盖超限/异常整体回滚，提交号与工单号都不发出去
        seq = _next_commit(conn)
        ticket_no = _next_ticket_no(conn)

        # 只动该班组在该区间上的覆盖统计（不扫描设备、不读其他工单）
        touched = coverage.add_coverage(
            conn, "coverage", team_id, start, end, delta=+1
        )

        conn.execute(
            "INSERT INTO tickets (ticket_no, team_id, device_start, device_end, "
            "issue_seq, is_returned) VALUES (?, ?, ?, ?, ?, 0)",
            (ticket_no, team_id, start, end, seq),
        )
        conn.execute(
            "INSERT INTO commit_events (seq, kind, team_id, ticket_no, device_start, "
            "device_end) VALUES (?, 'issue', ?, ?, ?, ?)",
            (seq, team_id, ticket_no, start, end),
        )
        conn.execute("UPDATE commit_seq SET next_seq = ? WHERE id = 1", (seq + 1,))
        conn.execute("UPDATE ticket_seq SET next_no = ? WHERE id = 1", (ticket_no + 1,))

    return IssueResponse(
        seq=seq,
        ticket_no=ticket_no,
        team_id=team_id,
        device_start=start,
        device_end=end,
        coverage_touched=touched,
    )


# ---------- 工单交回 ----------


def return_ticket(
    conn: sqlite3.Connection, ticket_no: int, team_id: int | None
) -> ReturnResponse:
    """凭单号交回工单。重复交回幂等：不占提交号、不改覆盖、不影响其他单。"""
    ticket = conn.execute(
        "SELECT ticket_no, team_id, device_start, device_end, is_returned, return_seq "
        "FROM tickets WHERE ticket_no = ?",
        (ticket_no,),
    ).fetchone()
    if ticket is None:
        raise TicketNotFoundError(f"工单号 {ticket_no} 不存在")
    if team_id is not None and int(team_id) != int(ticket["team_id"]):
        raise TeamMismatchError(
            f"工单 {ticket_no} 属于班组 {ticket['team_id']}，不能由班组 {team_id} 交回"
        )

    # 重复交回：幂等成功，不产生任何写入
    if int(ticket["is_returned"]) == 1:
        return ReturnResponse(
            seq=int(ticket["return_seq"]),  # 该单有效交回时的提交号
            ticket_no=ticket_no,
            team_id=int(ticket["team_id"]),
            already_returned=True,
            coverage_touched=0,
        )

    with conn:
        seq = _next_commit(conn)
        touched = coverage.add_coverage(
            conn,
            "coverage",
            int(ticket["team_id"]),
            int(ticket["device_start"]),
            int(ticket["device_end"]),
            delta=-1,
        )
        conn.execute(
            "UPDATE tickets SET is_returned = 1, return_seq = ? WHERE ticket_no = ?",
            (seq, ticket_no),
        )
        conn.execute(
            "INSERT INTO commit_events (seq, kind, team_id, ticket_no, device_start, "
            "device_end) VALUES (?, 'return', ?, ?, ?, ?)",
            (
                seq,
                int(ticket["team_id"]),
                ticket_no,
                int(ticket["device_start"]),
                int(ticket["device_end"]),
            ),
        )
        conn.execute("UPDATE commit_seq SET next_seq = ? WHERE id = 1", (seq + 1,))

    return ReturnResponse(
        seq=seq,
        ticket_no=ticket_no,
        team_id=int(ticket["team_id"]),
        already_returned=False,
        coverage_touched=touched,
    )


# ---------- 批量写入 ----------


def _check_state_precondition(conn: sqlite3.Connection, item: BatchItem) -> sqlite3.Row | None:
    row = conn.execute(
        "SELECT status, updated_seq FROM main_state WHERE device_id = ?",
        (item.device_id,),
    ).fetchone()
    if item.op == "register":
        if row is not None:
            raise StaleOperationError(
                f"设备 {item.device_id} 已登记，不能重复登记（请用 correct/revoke）"
            )
        if item.new_status is None:
            raise StaleOperationError(f"设备 {item.device_id} 登记必须提供 new_status")
    else:
        if row is None:
            raise StaleOperationError(
                f"设备 {item.device_id} 未登记，无法{item.op}"
            )
        if item.op == "correct" and item.new_status is None:
            raise StaleOperationError(f"设备 {item.device_id} 更正必须提供 new_status")
    return row


def apply_batch(conn: sqlite3.Connection, team_id: int, items: list[BatchItem]) -> BatchResponse:
    """整批资格校验 + 单事务写入。

    资格只看覆盖统计（不读工单明细）：本班组在该设备上有有效覆盖即可写
    （无工单照常写，不拦）；他组覆盖则该设备被拦。**任一**设备被拦 ->
    整批不写日志、不发提交号，返回全部被拦设备。
    """
    # ---- 第一阶段：只读资格探查（不开启写事务，被拦时零写入）----
    blocked: list[BlockedDevice] = []
    total_coverage_reads = 0
    per_device_probes: dict[int, int] = {}

    for item in items:
        # 覆盖探查不读工单明细：一次跨组查询拿到覆盖该设备的全部班组段
        # （实读行数即探查条数，未命中也按 1 次计，每台最多 42 条）
        rows = coverage.probe_device_all(conn, "coverage", item.device_id)
        probes = len(rows) or 1
        per_device_probes[item.device_id] = probes
        total_coverage_reads += probes

        own = [r for r in rows if int(r["team_id"]) == team_id]
        if not own:
            # 本班组没有有效工单：若他组覆盖则拦，否则“无工单照常写”放行
            other_rows = [r for r in rows if int(r["team_id"]) != team_id]
            if other_rows:
                blocked.append(
                    BlockedDevice(
                        device_id=item.device_id,
                        reason="foreign_coverage",
                        blocking_team_id=int(other_rows[0]["team_id"]),
                        probes=probes,
                    )
                )

    if blocked:
        # 遇拦整批不写日志、不发提交号；仍返回实读统计
        return BatchResponse(
            seq=0,
            team_id=team_id,
            item_count=len(items),
            written_count=0,
            blocked=blocked,
            total_coverage_reads=total_coverage_reads,
            total_state_reads=0,
            total_writes=0,
            team_coverage_reads=total_coverage_reads,
            team_state_reads=0,
            team_writes=0,
        )

    # ---- 第二阶段：状态前提校验 + 单事务写入 ----
    with conn:
        seq = _next_commit(conn)
        state_reads = 0
        for item in items:
            row = _check_state_precondition(conn, item)
            state_reads += 1  # 主表探查，未命中也计
            old_status = None if row is None else row["status"]

            if item.op == "register":
                conn.execute(
                    "INSERT INTO main_state (device_id, status, updated_seq) "
                    "VALUES (?, ?, ?)",
                    (item.device_id, item.new_status, seq),
                )
            elif item.op == "correct":
                conn.execute(
                    "UPDATE main_state SET status = ?, updated_seq = ? WHERE device_id = ?",
                    (item.new_status, seq, item.device_id),
                )
            else:  # revoke
                conn.execute("DELETE FROM main_state WHERE device_id = ?", (item.device_id,))

            conn.execute(
                "INSERT INTO change_log (seq, device_id, team_id, op, old_status, new_status) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (seq, item.device_id, team_id, item.op, old_status, item.new_status),
            )
            conn.execute(
                "INSERT INTO commit_events (seq, kind, team_id, device_id, op, new_status) "
                "VALUES (?, 'batch', ?, ?, ?, ?)",
                (seq, team_id, item.device_id, item.op, item.new_status),
            )

        conn.execute("UPDATE commit_seq SET next_seq = ? WHERE id = 1", (seq + 1,))

    return BatchResponse(
        seq=seq,
        team_id=team_id,
        item_count=len(items),
        written_count=len(items),
        blocked=[],
        total_coverage_reads=total_coverage_reads,
        total_state_reads=state_reads,
        total_writes=len(items),
        team_coverage_reads=total_coverage_reads,
        team_state_reads=state_reads,
        team_writes=len(items),
    )
