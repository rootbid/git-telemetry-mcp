"""get_active_context_pack — prompt-optimized context blob."""

import asyncio
import os

from git_telemetry_mcp.porcelain import parse_porcelain_v2
from git_telemetry_mcp.schema import serialize_telemetry_payload


async def get_active_context_pack(arguments: dict) -> str:
    repo_path = arguments.get("repo_path", ".")

    branch_cmd = ["git", "-C", repo_path, "branch", "--show-current"]
    log_cmd = ["git", "-C", repo_path, "log", "-5", "--format=%h %s (%cr)"]
    status_cmd = ["git", "-C", repo_path, "status", "--porcelain=v2", "--branch"]
    remote_cmd = ["git", "-C", repo_path, "remote", "-v"]
    upstream_cmd = ["git", "-C", repo_path, "log", "@{u}..HEAD", "--oneline"]
    # Merge/rebase state checks are independent too; run all seven at once.
    merge_head_cmd = ["git", "-C", repo_path, "rev-parse", "--verify", "MERGE_HEAD"]
    # Absolute paths: relative --git-path output would otherwise be resolved
    # against the server's working directory rather than the repository.
    rebase_cmd = [
        "git",
        "-C",
        repo_path,
        "rev-parse",
        "--path-format=absolute",
        "--git-path",
        "rebase-merge",
        "--git-path",
        "rebase-apply",
    ]

    procs = await asyncio.gather(
        asyncio.create_subprocess_exec(
            *branch_cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        ),
        asyncio.create_subprocess_exec(
            *log_cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        ),
        asyncio.create_subprocess_exec(
            *status_cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        ),
        asyncio.create_subprocess_exec(
            *remote_cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        ),
        asyncio.create_subprocess_exec(
            *upstream_cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        ),
        asyncio.create_subprocess_exec(
            *merge_head_cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        ),
        asyncio.create_subprocess_exec(
            *rebase_cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        ),
    )

    (
        (branch_out, _),
        (log_out, _),
        (status_out, _),
        (remote_out, _),
        (upstream_out, _),
        _merge_result,
        (rebase_out, _),
    ) = await asyncio.gather(*(proc.communicate() for proc in procs))
    in_merge = procs[5].returncode == 0

    # Parse modified files from status
    status_text = status_out.decode(errors="replace")
    modified_files = [entry.path for entry in parse_porcelain_v2(status_text)]
    head_oid = next(
        (
            line.split(" ", 2)[2]
            for line in status_text.splitlines()
            if line.startswith("# branch.oid ")
        ),
        "",
    )

    in_rebase = any(
        os.path.isdir(path)
        for path in rebase_out.decode().strip().splitlines()
        if path
    )

    branch = branch_out.decode().strip()
    detached = not branch and head_oid not in ("", "(initial)")
    where = f"detached HEAD at {head_oid[:7]}" if detached else f"'{branch}'"
    result = {
        "branch": branch,
        "recent_commits": log_out.decode().strip().splitlines(),
        "modified_files": modified_files[:20],
        "unpushed_commits": upstream_out.decode().strip().splitlines(),
        "remotes": remote_out.decode().strip().splitlines(),
        "state": {
            "in_merge": in_merge,
            "in_rebase": in_rebase,
            "detached_head": detached,
        },
        "summary": (
            f"On {where} with {len(modified_files)} modified files, "
            f"{len(upstream_out.decode().strip().splitlines())} unpushed commits"
        ),
    }
    return serialize_telemetry_payload(result, repo_path=repo_path)
