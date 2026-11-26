"""资格查询服务：返回所用提交点上的设备状态与工单写入资格。

两条读取路径（沿用旧的择源规则与状态限额，覆盖探查另计）：

1) ``replica_snapshot`` —— 副本进度达到/超过 ``min_commit``
   整批固定在同一副本快照：资格读副本 ``coverage_replica``，设备状态读
   ``read_index``。``used_seq`` 为副本快照提交号。

2) ``primary_snapshot`` —— 副本落后于 ``min_commit``
   查询不等待、不推进副本；直接读**本次**主库快照（查询开始读库那一刻的主库
   提交点）：资格读主库 ``coverage``，状态读 ``main_state``。``used_seq`` 为
   主库快照提交号。

计量（未命中也计）：
- 覆盖探查：每台设备对覆盖统计实读的行数，未命中按 1 次；每台硬上限 42；
- 状态探查：每台设备对状态表/读索引的探查，未命中按 1 次。
任一额度不足整批 HTTP 400（quota_exceeded），不返回部分结果。
批写和查资格都不读工单明细（tickets 表）。
"""
from __future__ import annotations

import sqlite3

from . import coverage
from .models import EligibilityRequest, EligibilityResponse, EligibilityResult
from .primary import current_primary_seq
from .replay import replica_last_seq


class QuotaExceeded(Exception):
    def __init__(self, main_reads: int, coverage_reads: int, req: EligibilityRequest):
        self.main_reads = main_reads
        self.coverage_reads = coverage_reads
        self.req = req
        super().__init__(
            f"读取额度不足：状态探查 {main_reads}/{req.main_read_cap}，"
            f"覆盖探查 {coverage_reads}/{req.coverage_read_cap}"
        )


class PrimaryStaleError(Exception):
    """主库最新提交号还小于调用方签发的最低提交号。"""


def _classify(team_id: int, rows: list[sqlite3.Row]) -> tuple[str, int | None, bool]:
    """根据覆盖该设备的班组段判定资格原因。"""
    own = any(int(r["team_id"]) == team_id for r in rows)
    if own:
        return "own_valid_ticket", None, True
    other = next((int(r["team_id"]) for r in rows if int(r["team_id"]) != team_id), None)
    if other is not None:
        return "foreign_coverage", other, False
    return "no_valid_ticket", None, False


def _replica_lookup(
    replica: sqlite3.Connection, req: EligibilityRequest, snapshot_seq: int
) -> tuple[list[EligibilityResult], int, int]:
    results: list[EligibilityResult] = []
    main_reads = 0
    coverage_reads = 0

    for device_id in req.device_ids:
        rows = coverage.probe_device_all(replica, "coverage_replica", device_id)
        probes = len(rows) or 1  # 未命中也计
        coverage_reads += probes
        reason, blocking_team, eligible = _classify(req.team_id, rows)

        idx = replica.execute(
            "SELECT status, is_revoked FROM read_index "
            "WHERE device_id = ? AND updated_seq <= ?",
            (device_id, snapshot_seq),
        ).fetchone()
        main_reads += 1  # 状态探查，未命中也计

        if idx is None:
            results.append(
                EligibilityResult(
                    device_id=device_id, eligible=eligible, reason=reason,
                    blocking_team_id=blocking_team, registered=False, probes=probes,
                )
            )
        elif int(idx["is_revoked"]):
            results.append(
                EligibilityResult(
                    device_id=device_id, eligible=eligible, reason=reason,
                    blocking_team_id=blocking_team, registered=False, probes=probes,
                )
            )
        else:
            results.append(
                EligibilityResult(
                    device_id=device_id, eligible=eligible, reason=reason,
                    blocking_team_id=blocking_team, registered=True,
                    status=idx["status"], probes=probes,
                )
            )
    return results, main_reads, coverage_reads


def _primary_lookup(
    primary: sqlite3.Connection, req: EligibilityRequest
) -> tuple[list[EligibilityResult], int, int]:
    results: list[EligibilityResult] = []
    main_reads = 0
    coverage_reads = 0

    for device_id in req.device_ids:
        rows = coverage.probe_device_all(primary, "coverage", device_id)
        probes = len(rows) or 1
        coverage_reads += probes
        reason, blocking_team, eligible = _classify(req.team_id, rows)

        state_row = primary.execute(
            "SELECT status FROM main_state WHERE device_id = ?", (device_id,)
        ).fetchone()
        main_reads += 1  # 状态探查，未命中也计

        results.append(
            EligibilityResult(
                device_id=device_id,
                eligible=eligible,
                reason=reason,
                blocking_team_id=blocking_team,
                registered=state_row is not None,
                status=None if state_row is None else state_row["status"],
                probes=probes,
            )
        )
    return results, main_reads, coverage_reads


def execute_query(
    primary: sqlite3.Connection,
    replica: sqlite3.Connection,
    req: EligibilityRequest,
) -> EligibilityResponse:
    # 显式延迟事务：整批固定在同一数据库快照上，查询途中到达的新提交不影响本批
    primary.execute("BEGIN DEFERRED")
    replica.execute("BEGIN DEFERRED")
    try:
        primary_snapshot_seq = current_primary_seq(primary)
        if primary_snapshot_seq < req.min_commit:
            raise PrimaryStaleError(
                f"主库最新提交号为 {primary_snapshot_seq}，低于调用方签发的最低提交号 "
                f"{req.min_commit}"
            )

        replica_seq = replica_last_seq(replica)
        if replica_seq >= req.min_commit:
            # 副本达标：资格读副本，沿用副本快照路径
            results, main_reads, coverage_reads = _replica_lookup(
                replica, req, replica_seq
            )
            served_from = "replica_snapshot"
            used_seq = replica_seq
        else:
            # 副本落后：读本次主库快照，不等待、不推进副本
            results, main_reads, coverage_reads = _primary_lookup(primary, req)
            served_from = "primary_snapshot"
            used_seq = primary_snapshot_seq
    finally:
        primary.commit()
        replica.commit()

    if main_reads > req.main_read_cap or coverage_reads > req.coverage_read_cap:
        raise QuotaExceeded(main_reads, coverage_reads, req)

    return EligibilityResponse(
        used_seq=used_seq,
        replica_current_seq=replica_seq,
        served_from=served_from,
        results=results,
        main_reads=main_reads,
        coverage_reads=coverage_reads,
    )
