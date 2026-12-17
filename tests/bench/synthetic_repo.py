"""Synthetic large repository for the Phase 3 warm-path benchmark.

Reflog files are written directly (git would take minutes to produce 100k
entries); commits come from ``git fast-import`` so refs and objects are real.
"""

from __future__ import annotations

import statistics
import subprocess
import time
from collections.abc import Awaitable, Callable
from pathlib import Path

_ZERO = "0" * 40


def _git(repo: Path, *args: str, stdin: bytes | None = None) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, input=stdin, check=True, capture_output=True
    ).stdout.decode()


def build_synthetic_repo(
    root: Path,
    *,
    reflog_entries: int = 100_000,
    branches: int = 50,
    commits: int = 2_000,
    span_days: int = 730,
    end: float | None = None,
) -> Path:
    """Create a repo whose HEAD reflog has ``reflog_entries`` evenly spaced lines."""
    end_ts = int(end if end is not None else time.time())
    start_ts = end_ts - span_days * 86400
    repo = root / "synthetic"
    repo.mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")

    step = max(1, (end_ts - start_ts) // max(1, commits))
    stream: list[str] = []
    for i in range(commits):
        ts = start_ts + i * step
        message = f"commit {i}"
        stream.append("commit refs/heads/main")
        stream.append(f"mark :{i + 1}")
        stream.append(f"committer Bench <bench@example.invalid> {ts} +0000")
        stream.append(f"data {len(message)}")
        stream.append(message)
        if i:
            stream.append(f"from :{i}")
        stream.append(f"M 644 inline file{i % 100}.txt")
        body = f"line {i}\n"
        stream.append(f"data {len(body)}")
        stream.append(body)
    _git(repo, "fast-import", "--quiet", stdin=("\n".join(stream) + "\n").encode())

    shas = _git(repo, "rev-list", "--reverse", "main").split()
    for b in range(branches):
        _git(repo, "branch", "-f", f"b{b}", shas[(b * 37) % len(shas)])

    span = end_ts - start_ts
    lines: list[str] = []
    prev = _ZERO
    for i in range(reflog_entries):
        ts = start_ts + (span * i) // max(1, reflog_entries - 1)
        new = shas[i % len(shas)]
        if i % 3:
            message = f"checkout: moving from main to b{i % branches}"
        else:
            message = f"commit: commit {i % len(shas)}"
        lines.append(f"{prev} {new} Bench <bench@example.invalid> {ts} +0000\t{message}\n")
        prev = new
    (repo / ".git" / "logs" / "HEAD").write_text("".join(lines))
    return repo


async def p95_ms(
    fn: Callable[[], Awaitable[object]], runs: int = 50, warmup: int = 3
) -> float:
    """Return the 95th-percentile latency of ``fn`` in milliseconds."""
    for _ in range(warmup):
        await fn()
    samples: list[float] = []
    for _ in range(runs):
        started = time.perf_counter()
        await fn()
        samples.append((time.perf_counter() - started) * 1000)
    return statistics.quantiles(samples, n=20)[-1]
