"""trace_file_evolution — line-by-line diff history for a file."""

import asyncio
import re

from git_telemetry_mcp.process import SafeProcessTimeout
from git_telemetry_mcp.schema import serialize_telemetry_payload

# Upper bound on concurrently running per-commit/per-stash git processes.
_MAX_CONCURRENT_GIT = 8
_MAX_COMMITS = 200


async def _git_output(*command: str) -> bytes:
    proc = await asyncio.create_subprocess_exec(
        *command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    out, _ = await proc.communicate()
    return out


_BLAME_GROUP = re.compile(r"^([0-9a-f]{40,64}) \d+ \d+ (\d+)$")


def _summarize_incremental_blame(text: str) -> dict[str, int]:
    """Lines per author, top five, from ``git blame --incremental`` output.

    Incremental output names each commit's author once and gives line counts
    per group, so it is a fraction of the size of ``--line-porcelain``, which
    repeats every header for every line and overran the output budget on
    large files (silently counting only the start of the file).
    """
    authors: dict[str, str] = {}
    lines_by_commit: dict[str, int] = {}
    current = ""
    for line in text.splitlines():
        group = _BLAME_GROUP.match(line)
        if group:
            current = group.group(1)
            lines_by_commit[current] = lines_by_commit.get(current, 0) + int(
                group.group(2)
            )
        elif line.startswith("author ") and current and current not in authors:
            authors[current] = line[7:]
    author_lines: dict[str, int] = {}
    for commit, count in lines_by_commit.items():
        author = authors.get(commit, "unknown")
        author_lines[author] = author_lines.get(author, 0) + count
    return dict(sorted(author_lines.items(), key=lambda item: -item[1])[:5])


async def _blame_summary(
    repo_path: str, file_path: str
) -> tuple[dict[str, int], str | None]:
    """Blame is the slowest part of this tool; degrade instead of failing it."""
    proc = await asyncio.create_subprocess_exec(
        "git",
        "-C",
        repo_path,
        "blame",
        "--incremental",
        "--",
        file_path,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, _ = await proc.communicate()
    except SafeProcessTimeout:
        return (
            {},
            "git blame did not finish within the time limit; blame_summary omitted.",
        )
    summary = _summarize_incremental_blame(out.decode(errors="replace"))
    if getattr(proc, "truncated", False):
        return (
            summary,
            "git blame output exceeded the size limit; blame_summary covers part of the file.",
        )
    return summary, None


async def trace_file_evolution(arguments: dict) -> str:
    file_path = arguments["file_path"]
    repo_path = arguments.get("repo_path", ".")
    max_commits = arguments.get("max_commits", 10)
    # Bound the per-commit fan-out and keep "-N" a valid count option.
    if not isinstance(max_commits, int) or isinstance(max_commits, bool):
        max_commits = 10
    max_commits = max(1, min(max_commits, _MAX_COMMITS))

    # Recent commits touching this file, the stash list, and the blame summary
    # are independent reads, so run them concurrently.
    log_cmd = [
        "git",
        "-C",
        repo_path,
        "log",
        f"-{max_commits}",
        "--format=%H|%an|%s|%ci",
        "--follow",
        "--",
        file_path,
    ]
    stash_list_cmd = ["git", "-C", repo_path, "stash", "list", "--format=%gd|%s"]
    log_out, stash_out, (blame_summary, blame_note) = await asyncio.gather(
        _git_output(*log_cmd),
        _git_output(*stash_list_cmd),
        _blame_summary(repo_path, file_path),
    )

    commits = []
    for line in log_out.decode().strip().splitlines():
        if not line:
            continue
        parts = line.split("|", 3)
        if len(parts) == 4:
            commits.append(
                {
                    "sha": parts[0],
                    "author": parts[1],
                    "message": parts[2],
                    "date": parts[3],
                }
            )

    stashes = []
    for line in stash_out.decode().strip().splitlines()[:5]:
        if not line:
            continue
        parts = line.split("|", 1)
        if len(parts) == 2:
            stashes.append(parts)

    # Per-commit diff stats and per-stash checks are independent; run them
    # concurrently with a bound so a large max_commits cannot fork-bomb.
    limit = asyncio.Semaphore(_MAX_CONCURRENT_GIT)

    async def bounded(*command: str) -> bytes:
        async with limit:
            return await _git_output(*command)

    diff_outputs, stash_outputs = await asyncio.gather(
        asyncio.gather(
            *(
                bounded(
                    "git",
                    "-C",
                    repo_path,
                    "show",
                    "--format=",
                    "--stat",
                    "--no-color",
                    commit["sha"],
                    "--",
                    file_path,
                )
                for commit in commits
            )
        ),
        asyncio.gather(
            *(
                # `git stash show` takes no pathspec; compare the stash commit
                # with its base (first parent) restricted to the file instead.
                bounded(
                    "git",
                    "-C",
                    repo_path,
                    "diff",
                    "--name-only",
                    f"{ref}^1",
                    ref,
                    "--",
                    file_path,
                )
                for ref, _message in stashes
            )
        ),
    )

    evolutions = [
        {
            **commit,
            "sha": commit["sha"][:8],
            "diff_stat": diff_out.decode().strip(),
        }
        for commit, diff_out in zip(commits, diff_outputs, strict=True)
    ]
    stash_hits = [
        {"ref": ref, "message": message}
        for (ref, message), check_out in zip(stashes, stash_outputs, strict=True)
        if check_out.decode().strip()
    ]

    result = {
        "file": file_path,
        "commit_history": evolutions,
        "stash_appearances": stash_hits,
        "blame_summary": blame_summary,
        "summary": f"{len(evolutions)} commits, {len(stash_hits)} stash appearances",
    }
    if blame_note:
        result["blame_note"] = blame_note
    return serialize_telemetry_payload(result, repo_path=repo_path)
