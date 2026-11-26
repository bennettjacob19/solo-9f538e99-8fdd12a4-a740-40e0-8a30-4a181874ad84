"""覆盖统计的区间段运算。

覆盖统计以「班组 + 互不重叠的规范段」保存：每个段 ``[device_start, device_end]``
记录该班组在该闭区间内持有的**有效工单数** ``ticket_count``。相邻且计数相同的段
会合并，因此同班组段之间永远留有空隙（计数为 0，不落行）。

硬约束（题目给定）：
- 一次签发或一次有效交回，对覆盖统计的改动 **最多 84 条**（实际 DELETE/INSERT
  的物理行数，零改动复用旧行不计）；
- 批写或查资格时，每台设备对覆盖统计的 **探查最多 42 条**（实读行数，未命中也
  按一次探查计）。
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from .models import MAX_COVERAGE_PROBES_PER_DEVICE, MAX_COVERAGE_TOUCHED_PER_ORDER


class CoverageTouchLimit(Exception):
    """单次签发/交回改动的覆盖统计条数超过 84。"""

    def __init__(self, touched: int):
        self.touched = touched
        super().__init__(
            f"覆盖统计改动 {touched} 条，超过单次上限 {MAX_COVERAGE_TOUCHED_PER_ORDER}"
        )


class CoverageProbeLimit(Exception):
    """单台设备探查的覆盖统计条数超过 42。"""

    def __init__(self, device_id: int, probes: int):
        self.device_id = device_id
        self.probes = probes
        super().__init__(
            f"设备 {device_id} 覆盖探查 {probes} 条，超过每台上限 "
            f"{MAX_COVERAGE_PROBES_PER_DEVICE}"
        )


@dataclass(frozen=True)
class Segment:
    start: int
    end: int
    count: int


def _overlapping_rows(
    conn: sqlite3.Connection, table: str, team_id: int, start: int, end: int
) -> list[sqlite3.Row]:
    """取出与闭区间 [start, end] 相交的全部段，按设备序排列。"""
    return conn.execute(
        f"SELECT id, device_start, device_end, ticket_count FROM {table} "
        "WHERE team_id = ? AND device_start <= ? AND device_end >= ? "
        "ORDER BY device_start, device_end",
        (team_id, end, start),
    ).fetchall()


def _merge_adjacent(segs: list[Segment]) -> list[Segment]:
    """相邻且计数相同的段合并为规范段。"""
    out: list[Segment] = []
    for seg in segs:
        if out and out[-1].end + 1 == seg.start and out[-1].count == seg.count:
            out[-1] = Segment(out[-1].start, seg.end, seg.count)
        else:
            out.append(seg)
    return out


def add_coverage(
    conn: sqlite3.Connection,
    table: str,
    team_id: int,
    start: int,
    end: int,
    delta: int,
) -> int:
    """把班组 team_id 在闭区间 [start, end] 上的有效工单数整体加 delta（+1/-1）。

    在调用方事务内执行。返回实际改动的覆盖统计物理行数（DELETE + INSERT，
    零改动复用旧行不计）；超过 84 抛 ``CoverageTouchLimit``（调用方整体回滚）。

    算法：把每个与新区间相交的旧段拆成「区间外前缀/后缀（原样保留）」与
    「区间内部分（计数加 delta）」；新区间中未被任何旧段覆盖的空隙按 delta
    落段（delta=-1 时计数为 0 不落行）。最后合并相邻同计数段。
    """
    old_rows = _overlapping_rows(conn, table, team_id, start, end)

    # 受影响设备全集上的原子切分点：新区间两端 + 每个相交旧段的两端（裁剪到区间）
    boundaries = {start, end + 1}
    for r in old_rows:
        r_lo, r_hi = int(r["device_start"]), int(r["device_end"])
        boundaries.add(max(start, r_lo))
        boundaries.add(min(end + 1, r_hi + 1))
    cuts = sorted(boundaries)

    old_spans = [
        (int(r["device_start"]), int(r["device_end"]), int(r["ticket_count"]))
        for r in old_rows
    ]

    def old_count_at(device: int) -> int:
        for lo, hi, cnt in old_spans:
            if lo <= device <= hi:
                return cnt
        return 0

    # 目标替换段（仅覆盖 [start, end] 内部）；段内旧计数恒定，取中点查旧值
    target: list[Segment] = []
    for lo, hi in zip(cuts, cuts[1:]):
        seg_start, seg_end = lo, hi - 1
        if seg_start > seg_end:
            continue
        mid = seg_start + (seg_end - seg_start) // 2
        new_count = old_count_at(mid) + delta
        if new_count > 0:
            target.append(Segment(seg_start, seg_end, new_count))
    target = _merge_adjacent(target)

    # 旧段在新区间外的前缀/后缀，原样保留
    preserved: list[Segment] = []
    for r_lo, r_hi, cnt in old_spans:
        if r_lo < start:
            preserved.append(Segment(r_lo, min(r_hi, start - 1), cnt))
        if r_hi > end:
            preserved.append(Segment(max(r_lo, end + 1), r_hi, cnt))

    # 全局再合并一次：前缀/后缀可能与区间内新段相邻且同计数，需接成规范段
    new_segments = _merge_adjacent(
        sorted(preserved + target, key=lambda s: (s.start, s.end))
    )

    # 落库：删除全部相交旧段，写入计算后的新段；按物理行计量
    touched = 0
    for r in old_rows:
        conn.execute(f"DELETE FROM {table} WHERE id = ?", (r["id"],))
        touched += 1
    for seg in new_segments:
        conn.execute(
            f"INSERT INTO {table} (team_id, device_start, device_end, ticket_count) "
            "VALUES (?, ?, ?, ?)",
            (team_id, seg.start, seg.end, seg.count),
        )
        touched += 1

    # 新区间边界外侧可能留有未参与上面计算、却与新段相邻同计数的现存段，
    # 在库里做一次相邻合并（只可能发生在 start-1 / end+1 两侧）。
    touched += _merge_db_neighbors(conn, table, team_id, start, end)

    if touched > MAX_COVERAGE_TOUCHED_PER_ORDER:
        raise CoverageTouchLimit(touched)
    return touched


def _merge_db_neighbors(
    conn: sqlite3.Connection, table: str, team_id: int, start: int, end: int
) -> int:
    """合并与区间边界相邻且计数相同的现存规范段，返回额外改动的物理行数。"""
    extra = 0
    for boundary_device, side in ((start - 1, "left"), (end + 1, "right")):
        neighbor = conn.execute(
            f"SELECT id, device_start, device_end, ticket_count FROM {table} "
            "WHERE team_id = ? AND device_start <= ? AND device_end >= ?",
            (team_id, boundary_device, boundary_device),
        ).fetchone()
        if neighbor is None:
            continue
        if side == "left":
            adjacent = conn.execute(
                f"SELECT id, device_start, device_end, ticket_count FROM {table} "
                "WHERE team_id = ? AND device_start = ?",
                (team_id, neighbor["device_end"] + 1),
            ).fetchone()
        else:
            adjacent = conn.execute(
                f"SELECT id, device_start, device_end, ticket_count FROM {table} "
                "WHERE team_id = ? AND device_end = ?",
                (team_id, neighbor["device_start"] - 1),
            ).fetchone()
        if adjacent is None or adjacent["ticket_count"] != neighbor["ticket_count"]:
            continue
        lo = min(neighbor["device_start"], adjacent["device_start"])
        hi = max(neighbor["device_end"], adjacent["device_end"])
        conn.execute(f"DELETE FROM {table} WHERE id IN (?, ?)",
                     (neighbor["id"], adjacent["id"]))
        conn.execute(
            f"INSERT INTO {table} (team_id, device_start, device_end, ticket_count) "
            "VALUES (?, ?, ?, ?)",
            (team_id, lo, hi, neighbor["ticket_count"]),
        )
        extra += 3  # 删 2 行 + 插 1 行
    return extra


def probe_device(
    conn: sqlite3.Connection, table: str, team_id: int, device_id: int
) -> list[sqlite3.Row]:
    """探查某班组覆盖中包含该设备的段（正常至多 1 条；读取按实读行计量）。

    超过每台 42 条的硬上限抛 ``CoverageProbeLimit``。未命中返回空列表（仍计 1 次
    探查，由调用方计量）。
    """
    rows = conn.execute(
        f"SELECT team_id, device_start, device_end, ticket_count FROM {table} "
        "WHERE team_id = ? AND device_start <= ? AND device_end >= ? "
        "ORDER BY device_start",
        (team_id, device_id, device_id),
    ).fetchall()
    if len(rows) > MAX_COVERAGE_PROBES_PER_DEVICE:
        raise CoverageProbeLimit(device_id, len(rows))
    return rows


def probe_device_all(
    conn: sqlite3.Connection, table: str, device_id: int
) -> list[sqlite3.Row]:
    """探查覆盖该设备的全部班组段（跨组），按班组序返回。

    一次查询拿到本班组与他组的覆盖，便于资格分类；实读行数即探查条数，
    未命中由调用方按 1 次计。超过每台 42 条抛 ``CoverageProbeLimit``。
    """
    rows = conn.execute(
        f"SELECT team_id, device_start, device_end, ticket_count FROM {table} "
        "WHERE device_start <= ? AND device_end >= ? ORDER BY team_id, device_start",
        (device_id, device_id),
    ).fetchall()
    if len(rows) > MAX_COVERAGE_PROBES_PER_DEVICE:
        raise CoverageProbeLimit(device_id, len(rows))
    return rows


def list_team_coverage(
    conn: sqlite3.Connection, table: str, team_id: int | None = None
) -> list[sqlite3.Row]:
    """查看覆盖统计（演练辅助，不计任何限额）。"""
    if team_id is None:
        return conn.execute(
            f"SELECT team_id, device_start, device_end, ticket_count FROM {table} "
            "ORDER BY team_id, device_start, device_end"
        ).fetchall()
    return conn.execute(
        f"SELECT team_id, device_start, device_end, ticket_count FROM {table} "
        "WHERE team_id = ? ORDER BY device_start, device_end",
        (team_id,),
    ).fetchall()
