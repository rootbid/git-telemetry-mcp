"""trace_file_evolution — line-by-line diff history for a file."""

import asyncio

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
    blame_cmd = [
        "git",
        "-C",
        repo_path,
        "blame",
        "--line-porcelain",
        "--",
        file_path,
    ]
    log_out, stash_out, blame_out = await asyncio.gather(
        _git_output(*log_cmd), _git_output(*stash_list_cmd), _git_output(*blame_cmd)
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

    author_lines: dict[str, int] = {}
    for line in blame_out.decode().splitlines():
        if line.startswith("author "):
            author = line[7:]
            author_lines[author] = author_lines.get(author, 0) + 1

    result = {
        "file": file_path,
        "commit_history": evolutions,
        "stash_appearances": stash_hits,
        "blame_summary": dict(sorted(author_lines.items(), key=lambda x: -x[1])[:5]),
        "summary": f"{len(evolutions)} commits, {len(stash_hits)} stash appearances",
    }
    return serialize_telemetry_payload(result, repo_path=repo_path)
