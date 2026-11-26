"""请求/响应模型（Pydantic v2）。

领域：值班员在 /docs 按班组和设备号闭区间签发写入工单，凭单号交回，
批写凭有效工单放行。设备号段 1～1048576（含未登记设备）。
"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, field_validator

# 设备号闭区间上/下界（含未登记设备）
DEVICE_MIN = 1
DEVICE_MAX = 1_048_576

# 硬约束：签发/交回每次最多改动的覆盖统计条数
MAX_COVERAGE_TOUCHED_PER_ORDER = 84
# 硬约束：批写/查资格时每台设备最多探查的覆盖统计条数
MAX_COVERAGE_PROBES_PER_DEVICE = 42

# 批写的三种操作
BatchOp = Literal["register", "correct", "revoke"]
# 设备状态取值
STATUS_VALUES = {"in_service", "maintenance", "overhaul"}


def _check_device(v: int) -> int:
    if not (DEVICE_MIN <= v <= DEVICE_MAX):
        raise ValueError(f"设备号必须在 [{DEVICE_MIN}, {DEVICE_MAX}] 闭区间内")
    return v


# ---------- 工单签发 ----------


class IssueRequest(BaseModel):
    team_id: int = Field(ge=1, description="签发班组号")
    device_start: int = Field(ge=DEVICE_MIN, le=DEVICE_MAX, description="设备号闭区间下界")
    device_end: int = Field(ge=DEVICE_MIN, le=DEVICE_MAX, description="设备号闭区间上界")

    @field_validator("device_start", "device_end")
    @classmethod
    def _device_in_range(cls, v: int) -> int:
        return _check_device(v)

    @field_validator("device_end")
    @classmethod
    def _closed_interval(cls, v: int, info) -> int:
        start = info.data.get("device_start")
        if start is not None and v < start:
            raise ValueError("闭区间上界 device_end 不能小于下界 device_start")
        return v


class IssueResponse(BaseModel):
    seq: int = Field(description="本次签发在共享提交序列上的提交号")
    ticket_no: int = Field(description="工单号（值班员凭此交回）")
    team_id: int
    device_start: int
    device_end: int
    coverage_touched: int = Field(description="本次实际改动的覆盖统计条数（<=84）")


# ---------- 工单交回 ----------


class ReturnRequest(BaseModel):
    ticket_no: int = Field(ge=1, description="签发时领到的工单号")
    team_id: int | None = Field(
        default=None,
        ge=1,
        description="可选班组号；与签发班组不一致时拒绝（重复交回不受影响）",
    )


class ReturnResponse(BaseModel):
    seq: int = Field(description="有效交回在共享提交序列上的提交号")
    ticket_no: int
    team_id: int
    already_returned: bool = Field(
        description="True 表示该单已交回过：本次为幂等重复交回，不占提交号、不改覆盖"
    )
    coverage_touched: int


# ---------- 批量写入（登记/更正/撤销） ----------


class BatchItem(BaseModel):
    device_id: int = Field(ge=DEVICE_MIN, le=DEVICE_MAX)
    op: BatchOp
    # register/correct 必填；revoke 忽略
    new_status: str | None = Field(default=None, description="register/correct 的目标状态")

    @field_validator("device_id")
    @classmethod
    def _device_in_range(cls, v: int) -> int:
        return _check_device(v)

    @field_validator("new_status")
    @classmethod
    def _check_status(cls, v: str | None) -> str | None:
        if v is not None and v not in STATUS_VALUES:
            raise ValueError(f"new_status 必须是 {sorted(STATUS_VALUES)} 之一")
        return v


class BatchRequest(BaseModel):
    team_id: int = Field(ge=1, description="提交班组号")
    items: list[BatchItem] = Field(min_length=1, description="整批变更，单事务提交")

    @field_validator("items")
    @classmethod
    def _no_duplicate_device(cls, v: list[BatchItem]) -> list[BatchItem]:
        ids = [i.device_id for i in v]
        if len(ids) != len(set(ids)):
            raise ValueError("同一批内设备号不能重复")
        return v


class BlockedDevice(BaseModel):
    device_id: int
    reason: Literal["no_valid_ticket", "foreign_coverage"]
    blocking_team_id: int | None = Field(
        default=None, description="异组覆盖时给出覆盖该设备的他组班组号"
    )
    probes: int = Field(description="该设备本次实际探查的覆盖统计条数（<=42）")


class BatchResponse(BaseModel):
    seq: int = Field(description="批写在共享提交序列上的提交号；被拦时不发放（响应里为 0）")
    team_id: int
    item_count: int = Field(description="请求里的条目数（含被拦设备）")
    written_count: int = Field(description="实际写入条数")
    blocked: list[BlockedDevice] = Field(description="全部被拦设备；非空则整批不写日志、不发提交号")
    # 全体与各班组分别计条（未命中也计），返回实读写数
    total_coverage_reads: int = Field(description="全体覆盖探查实读条数（含未命中）")
    total_state_reads: int = Field(description="全体设备状态实读条数（含未登记探查）")
    total_writes: int = Field(description="全体实际写入条数")
    team_coverage_reads: int = Field(description="本班组覆盖探查实读条数")
    team_state_reads: int = Field(description="本班组设备状态实读条数")
    team_writes: int = Field(description="本班组实际写入条数")


# ---------- 资格查询 ----------


class EligibilityRequest(BaseModel):
    team_id: int = Field(ge=1, description="班组号；返回该班组对设备的工单写入资格")
    device_ids: list[int] = Field(min_length=1, max_length=32, description="1～32 个不重复设备号")
    min_commit: int = Field(ge=1, description="调用方已签发（已见到）的最低提交号")
    main_read_cap: int = Field(ge=0, description="状态探查上限（未命中也计次）")
    coverage_read_cap: int = Field(ge=0, description="覆盖统计探查上限（每台最多 42 条）")

    @field_validator("device_ids")
    @classmethod
    def _no_duplicate_device(cls, v: list[int]) -> list[int]:
        if len(v) != len(set(v)):
            raise ValueError("设备号不能重复")
        return v

    @field_validator("device_ids")
    @classmethod
    def _device_in_range(cls, v: list[int]) -> list[int]:
        for d in v:
            _check_device(d)
        return v


class EligibilityResult(BaseModel):
    device_id: int
    eligible: bool = Field(description="该班组对该设备是否有工单写入资格")
    reason: Literal["own_valid_ticket", "no_valid_ticket", "foreign_coverage"]
    blocking_team_id: int | None = None
    registered: bool = Field(description="所用提交点上该设备是否已登记")
    status: str | None = None
    probes: int = Field(description="该设备实际探查的覆盖统计条数（<=42）")


class EligibilityResponse(BaseModel):
    used_seq: int = Field(description="所用提交点的提交号")
    replica_current_seq: int
    served_from: Literal["replica_snapshot", "primary_snapshot"]
    results: list[EligibilityResult]
    main_reads: int = Field(description="状态探查实读条数（含未命中）")
    coverage_reads: int = Field(description="覆盖统计实读条数（含未命中）")


# ---------- 副本回放 ----------


class AdvanceRequest(BaseModel):
    max_commits: int = Field(default=1, ge=1, description="本次最多回放的提交数")


class AdvanceResponse(BaseModel):
    applied_commits: list[int]
    replica_seq_before: int
    replica_seq_after: int


class FaultRequest(BaseModel):
    seq: int = Field(ge=1, description="回放该提交号前注入故障（HTTP 409）")


class FaultResponse(BaseModel):
    fault_seq: int
    cleared: bool


class ReplicaStatus(BaseModel):
    replica_seq: int
    primary_seq: int
    pending_commits: list[int]
    fault_seq: int | None


# ---------- 覆盖统计查看（演练辅助，不计入任何限额） ----------


class CoverageRow(BaseModel):
    team_id: int
    device_start: int
    device_end: int
    ticket_count: int


class CoverageResponse(BaseModel):
    seq: int
    rows: list[CoverageRow]
    source: Literal["primary", "replica"]
