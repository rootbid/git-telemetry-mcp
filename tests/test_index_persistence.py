"""Phase 3 exit criteria: restart resumes, deletion and corruption degrade."""

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from git_telemetry_mcp.index.registry import index_path

PROJECT = Path(__file__).resolve().parents[1]
WIDE = {"since": "2000-01-01T00:00:00Z", "until": "2099-01-01T00:00:00Z"}

SCRIPT = r"""
import asyncio, json, sys
from git_telemetry_mcp.index import registry
from git_telemetry_mcp.tools.git_timeline import git_timeline

async def main(repo):
    args = {"since": "2000-01-01T00:00:00Z", "until": "2099-01-01T00:00:00Z", "repo_path": repo}
    out = json.loads(await git_timeline(args))
    report = registry.last_report(repo)
    data = out["data"]
    meta = data.pop("_meta")
    print(json.dumps({
        "index": meta["index"],
        "reflog_lines": report.reflog_lines if report else None,
        "data": data,
    }))

asyncio.run(main(sys.argv[1]))
"""


def run_process(repo: Path, **env: str) -> dict:
    result = subprocess.run(
        [sys.executable, "-c", SCRIPT, str(repo)],
        cwd=PROJECT, env={**os.environ, **env}, capture_output=True, text=True, check=True,
    )
    return json.loads(result.stdout.strip().splitlines()[-1])


def git_dir(repo: Path) -> Path:
    out = subprocess.run(
        ["git", "rev-parse", "--path-format=absolute", "--git-dir"],
        cwd=repo, capture_output=True, text=True, check=True,
    ).stdout
    return Path(out.strip())


def test_restart_resumes_without_rescan(repo_with_history):
    first = run_process(repo_with_history)
    assert first["index"] == "cold" and first["reflog_lines"] > 0
    second = run_process(repo_with_history)
    assert second["index"] == "warm"
    assert second["reflog_lines"] == 0
    assert second["data"] == first["data"]


def test_deleted_index_degrades_to_cold(repo_with_history):
    first = run_process(repo_with_history)
    path = index_path(git_dir(repo_with_history))
    assert path.exists()
    for suffix in ("", "-wal", "-shm"):
        Path(f"{path}{suffix}").unlink(missing_ok=True)
    second = run_process(repo_with_history)
    assert second["index"] == "cold"
    assert second["data"] == first["data"]


async def test_index_deleted_while_running_is_recreated(repo_with_history):
    from git_telemetry_mcp.tools.git_timeline import git_timeline

    args = {**WIDE, "repo_path": str(repo_with_history)}
    first = json.loads(await git_timeline(args))
    path = index_path(git_dir(repo_with_history))
    for suffix in ("", "-wal", "-shm"):
        Path(f"{path}{suffix}").unlink(missing_ok=True)
    second = json.loads(await git_timeline(args))
    assert second["data"].pop("_meta")["index"] == "cold"
    first["data"].pop("_meta")
    assert second == first
    assert path.exists()


def test_corrupt_index_rebuilds(repo_with_history):
    first = run_process(repo_with_history)
    path = index_path(git_dir(repo_with_history))
    for suffix in ("-wal", "-shm"):
        Path(f"{path}{suffix}").unlink(missing_ok=True)
    path.write_bytes(b"\x00garbage" * 4096)
    second = run_process(repo_with_history)
    assert second["index"] == "cold"
    assert second["data"] == first["data"]


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_unwritable_cache_dir_uses_memory(repo_with_history, tmp_path):
    locked = tmp_path / "locked"
    locked.mkdir(mode=0o500)
    locked.chmod(0o500)
    oracle = run_process(repo_with_history, GIT_TELEMETRY_INDEX="0")
    try:
        result = run_process(repo_with_history, GIT_TELEMETRY_INDEX_DIR=str(locked / "index"))
    finally:
        locked.chmod(0o700)
    assert result["index"] == "cold"
    assert result["data"]["summary"] == oracle["data"]["summary"]


def test_concurrent_processes_share_index(tmp_path, monkeypatch):
    sys.path.insert(0, str(PROJECT / "tests"))
    from bench.synthetic_repo import build_synthetic_repo

    repo = build_synthetic_repo(tmp_path, reflog_entries=20_000, commits=300, branches=20, span_days=60)
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", SCRIPT, str(repo)],
            cwd=PROJECT, env=dict(os.environ), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        for _ in range(2)
    ]
    outputs = [p.communicate(timeout=120) for p in procs]
    for proc, (out, err) in zip(procs, outputs, strict=True):
        assert proc.returncode == 0, err
        assert json.loads(out.strip().splitlines()[-1])["index"] in {"cold", "warm"}

    expected_reflog_lines = sum(
        len(p.read_bytes().splitlines()) for p in (repo / ".git" / "logs").rglob("*") if p.is_file()
    )
    with sqlite3.connect(index_path(git_dir(repo))) as conn:
        (reflog_rows,) = conn.execute("SELECT COUNT(*) FROM events WHERE type='reflog'").fetchone()
        (commit_rows,) = conn.execute("SELECT COUNT(*) FROM events WHERE type='commit'").fetchone()
        (distinct_commits,) = conn.execute(
            "SELECT COUNT(DISTINCT key) FROM events WHERE type='commit'"
        ).fetchone()
    assert reflog_rows == expected_reflog_lines
    assert commit_rows == distinct_commits == 300
