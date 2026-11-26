"""进程级崩溃接续：CLI 在某提交落盘后 os._exit，重跑从下一提交继续，不重复回放。"""
from __future__ import annotations

import os
import subprocess
import sys

from app.config import get_paths
from app.db import init_primary, init_replica
from app.primary import apply_batch, issue_ticket
from app import replay
from app.models import BatchItem


def _run_cli(tmp_path, *args: str) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env["DATA_DIR"] = str(tmp_path)
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env["PYTHONPATH"] = root
    return subprocess.run(
        [sys.executable, os.path.join(root, "scripts", "replay.py"), *args],
        env=env, capture_output=True, text=True,
    )


def test_crash_after_commit_then_resume(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("PRIMARY_DB", str(tmp_path / "primary.sqlite3"))
    monkeypatch.setenv("REPLICA_DB", str(tmp_path / "replica.sqlite3"))
    primary = init_primary(get_paths().primary)
    # 混合工单流：签单、批写、签单，共 4 个提交
    issue_ticket(primary, 1, 1, 10)
    apply_batch(primary, 1, [BatchItem(device_id=1, op="register",
                                       new_status="maintenance")])
    issue_ticket(primary, 2, 20, 30)
    apply_batch(primary, 1, [BatchItem(device_id=2, op="register",
                                       new_status="in_service")])
    primary.close()

    crashed = _run_cli(tmp_path, "--max-commits", "10", "--crash-at", "2")
    assert crashed.returncode == 1 and "CRASH" in crashed.stderr

    status1 = _run_cli(tmp_path, "--status")
    assert "replica_seq=2" in status1.stdout

    resumed = _run_cli(tmp_path, "--max-commits", "10")
    assert resumed.returncode == 0
    assert "applied seq=3" in resumed.stdout and "applied seq=4" in resumed.stdout
    assert "applied seq=1" not in resumed.stdout and "applied seq=2" not in resumed.stdout

    status2 = _run_cli(tmp_path, "--status")
    assert "replica_seq=4" in status2.stdout and "pending=[]" in status2.stdout

    # 接续后副本覆盖与读索引完整
    replica = init_replica(get_paths().replica)
    assert replay.replica_last_seq(replica) == 4
    cov_teams = {r[0] for r in replica.execute(
        "SELECT DISTINCT team_id FROM coverage_replica")}
    assert cov_teams == {1, 2}
    idx = {r[0] for r in replica.execute("SELECT device_id FROM read_index")}
    assert idx == {1, 2}
    replica.close()


def test_fault_via_db_blocks_cli(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("PRIMARY_DB", str(tmp_path / "primary.sqlite3"))
    monkeypatch.setenv("REPLICA_DB", str(tmp_path / "replica.sqlite3"))
    primary = init_primary(get_paths().primary)
    issue_ticket(primary, 1, 1, 10)
    replica = init_replica(get_paths().replica)
    replay.set_fault_seq(replica, 1)
    primary.close()
    replica.close()

    proc = _run_cli(tmp_path, "--max-commits", "5")
    assert proc.returncode == 2 and "FAULT" in proc.stderr
    assert "replica_seq=0" in _run_cli(tmp_path, "--status").stdout
