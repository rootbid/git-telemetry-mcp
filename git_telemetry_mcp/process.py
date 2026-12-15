"""Bounded, isolated subprocesses and centralized repository validation."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_REAL_CREATE_SUBPROCESS_EXEC = asyncio.create_subprocess_exec

DEFAULT_TIMEOUT_SECONDS = 15.0
DEFAULT_MAX_OUTPUT_BYTES = 1_000_000
MAX_OUTPUT_BYTES = DEFAULT_MAX_OUTPUT_BYTES


class SafeProcessTimeout(TimeoutError):
    """Raised when a child process exceeds its execution deadline."""


@dataclass(slots=True)
class CommandResult:
    """Small subprocess result with bounded byte streams."""

    returncode: int
    stdout: bytes
    stderr: bytes


class SafeProcess:
    """Wrap an asyncio process with a deadline and output budget."""

    def __init__(
        self, process: asyncio.subprocess.Process, timeout: float, max_output: int
    ):
        self._process = process
        self._timeout = timeout
        self._max_output = max(1, max_output)
        # Set when stdout exceeded the output budget and was cut short.
        self.truncated = False

    @property
    def returncode(self) -> int | None:
        return self._process.returncode

    async def communicate(self, input: bytes | None = None) -> tuple[bytes, bytes]:
        try:
            return await asyncio.wait_for(
                self._bounded_communicate(input), timeout=self._timeout
            )
        except TimeoutError as exc:
            if self._process.returncode is None:
                self._process.kill()
            await self._process.wait()
            raise SafeProcessTimeout(
                f"subprocess timed out after {self._timeout:.3g}s"
            ) from exc

    async def _bounded_communicate(self, input: bytes | None) -> tuple[bytes, bytes]:
        """Like ``Process.communicate`` but retains at most ``max_output`` bytes.

        Output beyond the budget is drained and discarded rather than buffered,
        so a huge diff cannot exhaust memory, while the child still runs to
        completion and reports its real exit status.
        """
        process = self._process

        async def feed() -> None:
            if process.stdin is None:
                return
            try:
                if input:
                    process.stdin.write(input)
                    await process.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                process.stdin.close()

        async def read(stream: asyncio.StreamReader | None) -> bytes:
            if stream is None:
                return b""
            kept = bytearray()
            while chunk := await stream.read(65_536):
                room = self._max_output - len(kept)
                if room < len(chunk) and stream is process.stdout:
                    self.truncated = True
                if room > 0:
                    kept += chunk[:room]
            return bytes(kept)

        _, stdout, stderr = await asyncio.gather(
            feed(), read(process.stdout), read(process.stderr)
        )
        await process.wait()
        return stdout, stderr


def _env_for_subprocess(env: Mapping[str, str] | None) -> dict[str, str]:
    merged = dict(os.environ)
    if env:
        merged.update({str(key): str(value) for key, value in env.items()})
    # Do not allow a repository's system/global config to select arbitrary
    # helpers, aliases, credentials, or commands for telemetry inspection.
    merged.setdefault("GIT_CONFIG_NOSYSTEM", "1")
    merged.setdefault("GIT_CONFIG_SYSTEM", os.devnull)
    merged.setdefault("GIT_CONFIG_GLOBAL", os.devnull)
    merged.setdefault("GIT_OPTIONAL_LOCKS", "0")
    merged.setdefault("GIT_TERMINAL_PROMPT", "0")
    return merged


# Configuration overrides applied to every Git invocation. A repository's own
# .git/config is untrusted input: these keys can otherwise make "read-only"
# commands execute arbitrary programs (hooks, fsmonitor, external diff drivers,
# signature verifiers, pagers).
_SAFE_GIT_CONFIG: tuple[str, ...] = (
    "core.hooksPath=/dev/null",
    "core.fsmonitor=false",
    "core.pager=cat",
    "diff.external=",
    "diff.trustExitCode=false",
    "log.showSignature=false",
    "gpg.program=false",
    "gpg.openpgp.program=false",
    "gpg.ssh.program=false",
    "gpg.x509.program=false",
)
# Subcommands that can render diffs through configured textconv/external drivers.
_DIFF_RENDERING_SUBCOMMANDS = frozenset({"diff", "show", "log", "blame"})
# Subcommands that read worktree/index content and may invoke filter drivers.
_FILTERING_SUBCOMMANDS = frozenset(
    {"status", "diff", "blame", "stash", "checkout", "reset", "switch", "restore", "add"}
)
_FILTER_DRIVER_KEYS = ("clean", "smudge", "process")


def _subcommand_index(command: list[Any]) -> int | None:
    """Return the argv index of Git's subcommand, skipping global options."""
    index = 1
    while index < len(command):
        item = str(command[index])
        if item in {"-c", "-C"}:
            index += 2
            continue
        if item.startswith("-"):
            index += 1
            continue
        return index
    return None


def _harden_git_command(
    command: list[Any], filter_drivers: Sequence[str] = ()
) -> list[Any]:
    if not command or os.path.basename(str(command[0])) != "git":
        return command
    # Always prepend the overrides; their presence is never inferred from the
    # caller's arguments, which may be attacker-controlled. Config options are
    # placed before -C so they apply to the selected worktree.
    options: list[str] = []
    for setting in _SAFE_GIT_CONFIG:
        options.extend(("-c", setting))
    for driver in filter_drivers:
        for key in _FILTER_DRIVER_KEYS:
            options.extend(("-c", f"filter.{driver}.{key}="))
        options.extend(("-c", f"filter.{driver}.required=false"))
    command = [command[0], *options, *command[1:]]

    # Disable configured diff drivers by argv position, directly after the
    # subcommand, so no later argument can be mistaken for the flag.
    index = _subcommand_index(command)
    if index is None:
        return command
    subcommand = str(command[index])
    insert_at = index + 1
    if (
        subcommand == "stash"
        and insert_at < len(command)
        and str(command[insert_at]) == "show"
    ):
        insert_at += 1
    elif subcommand not in _DIFF_RENDERING_SUBCOMMANDS:
        return command
    command[insert_at:insert_at] = ["--no-ext-diff", "--no-textconv"]
    return command


def _git_worktree_argument(command: list[Any], cwd: Any) -> str | None:
    """Return the directory a Git command operates in (``-C`` or ``cwd``)."""
    index = 1
    selected: str | None = None
    while index < len(command):
        item = str(command[index])
        if item == "-C" and index + 1 < len(command):
            selected = os.path.join(selected or "", str(command[index + 1]))
            index += 2
            continue
        if item == "-c":
            index += 2
            continue
        if item.startswith("-"):
            index += 1
            continue
        break
    if selected is not None:
        return selected if cwd is None else os.path.join(os.fspath(cwd), selected)
    return os.fspath(cwd) if cwd is not None else None


async def _configured_filter_drivers(
    worktree: str | None, env: dict[str, str]
) -> list[str]:
    """List filter driver names defined in the repository's effective config."""
    argv = ["git"]
    for setting in _SAFE_GIT_CONFIG:
        argv.extend(("-c", setting))
    if worktree is not None:
        argv.extend(("-C", worktree))
    argv.extend(("config", "--null", "--name-only", "--get-regexp", r"^filter\."))
    try:
        process = await _REAL_CREATE_SUBPROCESS_EXEC(
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env=env,
        )
        stdout, _ = await SafeProcess(
            process, DEFAULT_TIMEOUT_SECONDS, DEFAULT_MAX_OUTPUT_BYTES
        ).communicate()
    except (OSError, SafeProcessTimeout):
        return []
    drivers: list[str] = []
    for raw_name in stdout.decode(errors="replace").split("\0"):
        # Keys look like filter.<driver>.<key>; driver names may contain dots.
        name = raw_name.strip()
        if name.lower().startswith("filter.") and name.count(".") >= 2:
            driver = name[len("filter.") : name.rindex(".")]
            if driver and driver not in drivers:
                drivers.append(driver)
    return drivers


async def safe_create_subprocess_exec(
    *command: Any,
    timeout: float | None = None,
    max_output: int | None = None,
    env: Mapping[str, str] | None = None,
    **kwargs: Any,
) -> SafeProcess:
    """Start a process with bounded output, deadline, and safe Git config."""
    timeout = (
        float(timeout)
        if timeout is not None
        else float(
            os.getenv("GIT_TELEMETRY_GIT_TIMEOUT_SECONDS", DEFAULT_TIMEOUT_SECONDS)
        )
    )
    max_output = (
        int(max_output)
        if max_output is not None
        else int(os.getenv("GIT_TELEMETRY_MAX_OUTPUT_BYTES", DEFAULT_MAX_OUTPUT_BYTES))
    )
    if "env" not in kwargs:
        kwargs["env"] = _env_for_subprocess(env)
    argv = list(command)
    filter_drivers: list[str] = []
    if argv and os.path.basename(str(argv[0])) == "git":
        index = _subcommand_index(argv)
        if index is not None and str(argv[index]) in _FILTERING_SUBCOMMANDS:
            # Neutralize repository-defined clean/smudge/process filters, which
            # Git would otherwise execute while reading worktree content.
            filter_drivers = await _configured_filter_drivers(
                _git_worktree_argument(argv, kwargs.get("cwd")), kwargs["env"]
            )
    argv = _harden_git_command(argv, filter_drivers)
    process = await _REAL_CREATE_SUBPROCESS_EXEC(*argv, **kwargs)
    return SafeProcess(process, timeout, max_output)


async def run_git(
    repo_path: str | os.PathLike[str],
    args: Sequence[str],
    *,
    timeout: float | None = None,
    max_output: int | None = None,
) -> CommandResult:
    """Run a Git command in a validated path using isolated configuration."""
    process = await safe_create_subprocess_exec(
        "git",
        "-C",
        os.fspath(repo_path),
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        timeout=timeout,
        max_output=max_output,
    )
    try:
        stdout, stderr = await process.communicate()
    except SafeProcessTimeout as exc:
        return CommandResult(-9, b"", str(exc).encode())
    return CommandResult(process.returncode or 0, stdout, stderr)


def _allowed_roots() -> list[Path] | None:
    """Return configured allow roots, or ``None`` when unrestricted."""
    raw_roots = os.getenv("GIT_TELEMETRY_ALLOWED_ROOTS", "")
    if not raw_roots.strip():
        return None
    roots: list[Path] = []
    for raw_root in raw_roots.split(os.pathsep):
        if not raw_root.strip():
            continue
        try:
            roots.append(Path(raw_root).expanduser().resolve(strict=True))
        except (OSError, RuntimeError):
            continue
    return roots


def _inside_roots(path: Path, roots: list[Path]) -> bool:
    return any(path == root or root in path.parents for root in roots)


def is_safe_git_argument(value: Any, *, max_length: int = 1024) -> bool:
    """True for a ref/revision string Git cannot mistake for an option.

    Rejects leading ``-`` (option injection such as ``--output=<file>``),
    control characters, and oversized values.
    """
    return (
        isinstance(value, str)
        and 0 < len(value) <= max_length
        and not value.startswith("-")
        and not any(ord(char) < 32 or ord(char) == 127 for char in value)
    )


async def verify_commit(repo_path: str | os.PathLike[str], revision: str) -> bool:
    """True when ``revision`` names an existing commit (not a path or option)."""
    if not is_safe_git_argument(revision):
        return False
    result = await run_git(
        repo_path,
        ["rev-parse", "--verify", "--quiet", "--end-of-options", f"{revision}^{{commit}}"],
    )
    return result.returncode == 0


_OUTSIDE_ROOTS = "outside GIT_TELEMETRY_ALLOWED_ROOTS"


class RepoPathError(ValueError):
    """A rejected repo_path. ``reason`` never contains the caller's path."""

    def __init__(self, message: str, reason: str) -> None:
        super().__init__(message)
        self.reason = reason


async def validate_repo_path(repo_path: Any) -> str:
    """Resolve and validate an existing Git worktree under optional allow roots."""
    if not isinstance(repo_path, (str, os.PathLike)) or not str(repo_path).strip():
        raise RepoPathError(
            "Invalid repo_path: expected a non-empty path to a Git worktree",
            "expected a non-empty path to a Git worktree",
        )
    roots = _allowed_roots()
    if roots is not None:
        # Check the roots before existence, so callers cannot probe which
        # paths exist outside them from the different error reasons.
        try:
            candidate = Path(repo_path).expanduser().resolve(strict=False)
        except (OSError, RuntimeError, TypeError, ValueError):
            candidate = None
        if candidate is None or not _inside_roots(candidate, roots):
            raise RepoPathError(
                f"Invalid repo_path {repo_path!r}: outside allowed roots", _OUTSIDE_ROOTS
            )
    try:
        canonical = Path(repo_path).expanduser().resolve(strict=True)
    except (OSError, RuntimeError, TypeError) as exc:
        raise RepoPathError(
            f"Invalid repo_path {repo_path!r}: {exc}", "path does not exist"
        ) from exc
    if not canonical.is_dir():
        raise RepoPathError(
            f"Invalid repo_path {repo_path!r}: not a directory", "not a directory"
        )

    if roots is not None and not _inside_roots(canonical, roots):
        raise RepoPathError(
            f"Invalid repo_path {repo_path!r}: outside allowed roots", _OUTSIDE_ROOTS
        )

    result = await run_git(
        canonical,
        [
            "rev-parse",
            "--is-inside-work-tree",
            "--path-format=absolute",
            "--show-toplevel",
            "--git-dir",
            "--git-common-dir",
        ],
    )
    lines = result.stdout.decode(errors="replace").splitlines()
    if result.returncode != 0 or not lines or lines[0].strip().lower() != "true":
        detail = result.stderr.decode(errors="replace").strip()
        suffix = f" ({detail})" if detail else ""
        raise RepoPathError(
            f"Invalid repo_path {repo_path!r}: not an existing Git worktree{suffix}",
            "not a Git worktree",
        )
    if roots is not None:
        # The path itself may sit inside an allowed root while Git operates on
        # a repository elsewhere: a parent worktree, or a ``.git`` file that
        # points at an outside gitdir. Every location Git will read or write
        # must also be inside the allowed roots.
        locations = [line.strip() for line in lines[1:] if line.strip()]
        if len(locations) != 3:
            raise RepoPathError(
                f"Invalid repo_path {repo_path!r}: outside allowed roots",
                _OUTSIDE_ROOTS,
            )
        for location in locations:
            try:
                resolved = Path(location).resolve(strict=True)
            except (OSError, RuntimeError):
                raise RepoPathError(
                    f"Invalid repo_path {repo_path!r}: outside allowed roots",
                    _OUTSIDE_ROOTS,
                ) from None
            if not _inside_roots(resolved, roots):
                raise RepoPathError(
                    f"Invalid repo_path {repo_path!r}: outside allowed roots",
                    _OUTSIDE_ROOTS,
                )
    return str(canonical)


def install_safe_subprocess() -> None:
    """Route legacy tool subprocess calls through the bounded launcher."""
    if asyncio.create_subprocess_exec is not safe_create_subprocess_exec:
        asyncio.create_subprocess_exec = safe_create_subprocess_exec  # type: ignore[assignment]


__all__ = [
    "DEFAULT_MAX_OUTPUT_BYTES",
    "DEFAULT_TIMEOUT_SECONDS",
    "MAX_OUTPUT_BYTES",
    "CommandResult",
    "RepoPathError",
    "SafeProcess",
    "SafeProcessTimeout",
    "install_safe_subprocess",
    "is_safe_git_argument",
    "run_git",
    "safe_create_subprocess_exec",
    "validate_repo_path",
    "verify_commit",
]
