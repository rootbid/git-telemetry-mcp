"""Correctness regressions for tool output."""

import json
import subprocess
from pathlib import Path

import pytest

from git_telemetry_mcp.tools.active_context_pack import get_active_context_pack
from git_telemetry_mcp.tools.file_evolution import trace_file_evolution
from git_telemetry_mcp.tools.uncommitted_drift import explain_uncommitted_drift


def _git(repo: Path, *args: str, check: bool = True) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=check, capture_output=True)


def _data(text: str) -> dict:
    return json.loads(text)["data"]


@pytest.mark.asyncio
async def test_in_rebase_detected_when_server_cwd_is_elsewhere(
    temp_git_repo, tmp_path, monkeypatch
):
    readme = temp_git_repo / "README.md"
    _git(temp_git_repo, "checkout", "-qb", "side")
    readme.write_text("side\n")
    _git(temp_git_repo, "commit", "-qam", "side")
    _git(temp_git_repo, "checkout", "-q", "main")
    readme.write_text("main\n")
    _git(temp_git_repo, "commit", "-qam", "main")
    _git(temp_git_repo, "rebase", "side", check=False)  # stops on the conflict

    monkeypatch.chdir(tmp_path)  # the server does not run inside the repo
    data = _data(await get_active_context_pack({"repo_path": str(temp_git_repo)}))
    assert data["state"]["in_rebase"] is True


@pytest.mark.asyncio
async def test_in_rebase_false_for_clean_repo(temp_git_repo, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    data = _data(await get_active_context_pack({"repo_path": str(temp_git_repo)}))
    assert data["state"] == {"in_merge": False, "in_rebase": False, "detached_head": False}


@pytest.mark.asyncio
async def test_stash_appearances_find_stashed_file(temp_git_repo):
    readme = temp_git_repo / "README.md"
    readme.write_text(readme.read_text() + "stashed change\n")
    _git(temp_git_repo, "stash", "push", "-q", "-m", "wip readme")
    (temp_git_repo / "other.txt").write_text("x\n")
    _git(temp_git_repo, "stash", "push", "-q", "--include-untracked", "-m", "wip other")

    data = _data(
        await trace_file_evolution(
            {"repo_path": str(temp_git_repo), "file_path": "README.md"}
        )
    )
    assert [hit["message"] for hit in data["stash_appearances"]] == [
        "On main: wip readme"
    ]


@pytest.mark.asyncio
async def test_directories_touched_is_sorted(temp_git_repo):
    for name in ("zeta", "alpha", "mid", "beta"):
        (temp_git_repo / name).mkdir()
        (temp_git_repo / name / "f.txt").write_text("x\n")
    _git(temp_git_repo, "add", ".")
    _git(temp_git_repo, "commit", "-qm", "dirs")
    for name in ("zeta", "alpha", "mid", "beta"):
        (temp_git_repo / name / "f.txt").write_text("y\n")

    data = _data(await explain_uncommitted_drift({"repo_path": str(temp_git_repo)}))
    assert list(data["analysis"]["directories_touched"]) == [
        "alpha",
        "beta",
        "mid",
        "zeta",
    ]
