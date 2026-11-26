"""FastAPI 入口：/docs 可交互试跑全部接口。"""
from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import asynccontextmanager, contextmanager

from fastapi import Depends, FastAPI, HTTPException

from . import coverage, replay
from .models import (
    AdvanceRequest,
    AdvanceResponse,
    BatchRequest,
    BatchResponse,
    CoverageResponse,
    CoverageRow,
    EligibilityRequest,
    EligibilityResponse,
    FaultRequest,
    FaultResponse,
    IssueRequest,
    IssueResponse,
    ReplicaStatus,
    ReturnRequest,
    ReturnResponse,
)
from .primary import (
    StaleOperationError,
    TeamMismatchError,
    TicketNotFoundError,
    apply_batch,
    current_primary_seq,
    issue_ticket,
    return_ticket,
)
from .query import PrimaryStaleError, QuotaExceeded, execute_query
from .state import close_state, init_state


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_state()
    try:
        yield
    finally:
        close_state()


app = FastAPI(
    title="值班写入工单与覆盖统计演练（主库 + 手动副本）",
    version="2.0.0",
    description=(
        "值班员按班组和设备号闭区间签发写入工单、凭单号交回；批写凭覆盖统计放行，"
        "异组重叠拦截、无工单照常写。签发/有效交回/批写共用提交序列；副本手动按序"
        "回放，覆盖与进度同事务落盘，重启从最后完整提交接续。"
    ),
    lifespan=lifespan,
)


@contextmanager
def _locked() -> Iterator[None]:
    from .state import state as app_state

    assert app_state is not None
    with app_state.lock:
        yield


def _dbs() -> tuple[sqlite3.Connection, sqlite3.Connection]:
    from .state import state as app_state

    assert app_state is not None
    return app_state.primary, app_state.replica


# ---------- 工单签发 / 交回 ----------


@app.post("/tickets/issue", response_model=IssueResponse, tags=["工单"])
def tickets_issue(
    req: IssueRequest,
    dbs: tuple[sqlite3.Connection, sqlite3.Connection] = Depends(_dbs),
) -> IssueResponse:
    """按班组和设备号闭区间签发写入工单，返回提交号与工单号。"""
    primary, _ = dbs
    with _locked():
        try:
            return issue_ticket(
                primary, req.team_id, req.device_start, req.device_end
            )
        except coverage.CoverageTouchLimit as exc:
            raise HTTPException(
                status_code=400,
                detail={
                    "error": "coverage_touch_limit",
                    "message": str(exc),
                    "coverage_touched": exc.touched,
                },
            ) from exc


@app.post("/tickets/return", response_model=ReturnResponse, tags=["工单"])
def tickets_return(
    req: ReturnRequest,
    dbs: tuple[sqlite3.Connection, sqlite3.Connection] = Depends(_dbs),
) -> ReturnResponse:
    """凭单号交回；重复交回幂等（不占提交号、不改覆盖、不影响其他单）。"""
    primary, _ = dbs
    with _locked():
        try:
            return return_ticket(primary, req.ticket_no, req.team_id)
        except TicketNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except TeamMismatchError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except coverage.CoverageTouchLimit as exc:
            raise HTTPException(
                status_code=400,
                detail={
                    "error": "coverage_touch_limit",
                    "message": str(exc),
                    "coverage_touched": exc.touched,
                },
            ) from exc


# ---------- 批量写入 ----------


@app.post("/maintenance/batch", response_model=BatchResponse, tags=["批写"])
def maintenance_batch(
    req: BatchRequest,
    dbs: tuple[sqlite3.Connection, sqlite3.Connection] = Depends(_dbs),
) -> BatchResponse:
    """整批登记/更正/撤销。异组覆盖拦截：列出全部被拦设备，整批不写日志、不发提交号。"""
    primary, _ = dbs
    with _locked():
        try:
            return apply_batch(primary, req.team_id, req.items)
        except StaleOperationError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except coverage.CoverageProbeLimit as exc:
            raise HTTPException(
                status_code=400,
                detail={
                    "error": "coverage_probe_limit",
                    "message": str(exc),
                    "device_id": exc.device_id,
                    "probes": exc.probes,
                },
            ) from exc
        except coverage.CoverageTouchLimit as exc:  # pragma: no cover - 批写不改动覆盖
            raise HTTPException(status_code=400, detail=str(exc)) from exc


# ---------- 资格查询 ----------


@app.post("/query", response_model=EligibilityResponse, tags=["查询"])
def query(
    req: EligibilityRequest,
    dbs: tuple[sqlite3.Connection, sqlite3.Connection] = Depends(_dbs),
) -> EligibilityResponse:
    """返回所用提交点上的设备状态和该班组的工单写入资格（不读工单明细）。"""
    primary, replica = dbs
    with _locked():
        try:
            return execute_query(primary, replica, req)
        except PrimaryStaleError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except QuotaExceeded as exc:
            raise HTTPException(
                status_code=400,
                detail={
                    "error": "quota_exceeded",
                    "message": str(exc),
                    "main_reads": exc.main_reads,
                    "coverage_reads": exc.coverage_reads,
                    "main_read_cap": exc.req.main_read_cap,
                    "coverage_read_cap": exc.req.coverage_read_cap,
                },
            ) from exc
        except coverage.CoverageProbeLimit as exc:
            raise HTTPException(
                status_code=400,
                detail={
                    "error": "coverage_probe_limit",
                    "message": str(exc),
                    "device_id": exc.device_id,
                    "probes": exc.probes,
                },
            ) from exc


# ---------- 覆盖统计查看（演练辅助，不计限额） ----------


@app.get("/coverage", response_model=CoverageResponse, tags=["覆盖统计"])
def get_coverage(
    source: str = "primary",
    team_id: int | None = None,
    dbs: tuple[sqlite3.Connection, sqlite3.Connection] = Depends(_dbs),
) -> CoverageResponse:
    """查看主库或副本的覆盖统计段（演练辅助接口，不参与任何读取计量）。"""
    primary, replica = dbs
    with _locked():
        if source == "replica":
            rows = coverage.list_team_coverage(replica, "coverage_replica", team_id)
            seq = replay.replica_last_seq(replica)
        else:
            rows = coverage.list_team_coverage(primary, "coverage", team_id)
            seq = current_primary_seq(primary)
    return CoverageResponse(
        seq=seq,
        source=source,
        rows=[
            CoverageRow(
                team_id=int(r["team_id"]),
                device_start=int(r["device_start"]),
                device_end=int(r["device_end"]),
                ticket_count=int(r["ticket_count"]),
            )
            for r in rows
        ],
    )


# ---------- 副本回放 ----------


@app.post("/replica/advance", response_model=AdvanceResponse, tags=["副本回放"])
def replica_advance(
    req: AdvanceRequest,
    dbs: tuple[sqlite3.Connection, sqlite3.Connection] = Depends(_dbs),
) -> AdvanceResponse:
    """手动推进副本：按提交顺序回放，覆盖、读索引与进度一起落盘。"""
    primary, replica = dbs
    with _locked():
        before = replay.replica_last_seq(replica)
        try:
            applied = replay.advance(primary, replica, req.max_commits)
        except replay.ReplayFault as exc:
            # 故障前已完整应用的提交保留；故障提交未开启事务，进度不变
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        after = replay.replica_last_seq(replica)
    return AdvanceResponse(
        applied_commits=applied,
        replica_seq_before=before,
        replica_seq_after=after,
    )


@app.get("/replica/status", response_model=ReplicaStatus, tags=["副本回放"])
def replica_status(
    dbs: tuple[sqlite3.Connection, sqlite3.Connection] = Depends(_dbs),
) -> ReplicaStatus:
    primary, replica = dbs
    with _locked():
        return ReplicaStatus(
            replica_seq=replay.replica_last_seq(replica),
            primary_seq=current_primary_seq(primary),
            pending_commits=replay.pending_commits(primary, replica),
            fault_seq=replay.get_fault_seq(replica),
        )


@app.post("/replica/fault", response_model=FaultResponse, tags=["故障注入"])
def replica_fault(
    req: FaultRequest,
    dbs: tuple[sqlite3.Connection, sqlite3.Connection] = Depends(_dbs),
) -> FaultResponse:
    """注入回放故障：副本推进到该提交号前中断（清除后可接续）。"""
    _, replica = dbs
    with _locked():
        replay.set_fault_seq(replica, req.seq)
    return FaultResponse(fault_seq=req.seq, cleared=False)


@app.delete("/replica/fault", response_model=FaultResponse, tags=["故障注入"])
def replica_fault_clear(
    dbs: tuple[sqlite3.Connection, sqlite3.Connection] = Depends(_dbs),
) -> FaultResponse:
    _, replica = dbs
    with _locked():
        old = replay.get_fault_seq(replica)
        replay.set_fault_seq(replica, None)
    return FaultResponse(fault_seq=old or 0, cleared=True)
