"""dev_activity — correlate shell history with git activity."""

import asyncio
import os
import re
from datetime import UTC, datetime
from pathlib import Path

from git_telemetry_mcp.schema import serialize_telemetry_payload
from git_telemetry_mcp.temporal import range_warning, resolve_time_bounds

DEFAULT_MAX_HISTORY_BYTES = 1_000_000
MAX_HISTORY_BYTES = DEFAULT_MAX_HISTORY_BYTES


def _history_max_bytes() -> int:
    """Return a bounded history read limit from trusted local configuration."""
    try:
        configured = int(
            os.getenv("GIT_TELEMETRY_MAX_HISTORY_BYTES", str(DEFAULT_MAX_HISTORY_BYTES))
        )
    except (TypeError, ValueError):
        configured = DEFAULT_MAX_HISTORY_BYTES
    return max(1, min(configured, 10_000_000))


def _path_is_under(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _configured_history_roots() -> list[Path]:
    roots: list[Path] = []
    for raw_root in os.getenv("GIT_TELEMETRY_ALLOWED_HISTORY_ROOTS", "").split(
        os.pathsep
    ):
        if not raw_root.strip():
            continue
        try:
            root = Path(raw_root).expanduser().resolve(strict=True)
        except (OSError, RuntimeError, TypeError, ValueError):
            continue
        if root.is_dir():
            roots.append(root)
    return roots


def _home_history_files() -> set[Path]:
    """Return existing history files detected directly under the user's home."""
    try:
        home = Path.home().expanduser().resolve(strict=True)
    except (OSError, RuntimeError, TypeError, ValueError):
        return set()

    candidates = [str(home / ".zsh_history"), str(home / ".bash_history")]
    histfile = os.environ.get("HISTFILE", "")
    if histfile:
        candidates.insert(0, histfile)

    detected: set[Path] = set()
    for raw_path in candidates:
        try:
            path = Path(raw_path).expanduser().resolve(strict=True)
        except (OSError, RuntimeError, TypeError, ValueError):
            continue
        if path.is_file() and _path_is_under(path, home):
            detected.add(path)
    return detected


_HISTORY_REJECTED = "History path is not permitted"


def _validate_history_path(raw_path: str | None) -> tuple[Path | None, str | None]:
    """Resolve a history path only when it is a regular file in an allowed area.

    Every rejection returns the same message so callers cannot use this tool
    to probe whether arbitrary paths exist or what kind of file they are.
    """
    if not isinstance(raw_path, str) or not raw_path.strip():
        return None, _HISTORY_REJECTED
    try:
        path = Path(raw_path).expanduser().resolve(strict=True)
    except (OSError, RuntimeError, TypeError, ValueError):
        return None, _HISTORY_REJECTED

    if not path.is_file():
        return None, _HISTORY_REJECTED
    if any(_path_is_under(path, root) for root in _configured_history_roots()):
        return path, None
    if path in _home_history_files():
        return path, None
    return None, _HISTORY_REJECTED


def _history_candidates() -> list[str]:
    """Return auto-detection candidates without treating arbitrary paths as safe."""
    candidates: list[str] = []
    histfile = os.environ.get("HISTFILE", "")
    if histfile:
        candidates.append(histfile)
    try:
        home = Path.home()
    except (OSError, RuntimeError):
        home = Path("~")
    candidates.extend([str(home / ".zsh_history"), str(home / ".bash_history")])
    return candidates


def _detect_history_file() -> str | None:
    for candidate in _history_candidates():
        path, _ = _validate_history_path(candidate)
        if path is not None:
            return str(path)
    return None


def read_history_tail(path: Path, limit: int) -> tuple[bytes, bool]:
    """Return at most ``limit`` bytes from the end of ``path``.

    History files are append-only, so the newest commands, the ones a time
    window asks about, are at the end. When the file is larger than the
    budget, the partial first line of the tail is dropped.
    """
    with path.open("rb") as stream:
        size = os.fstat(stream.fileno()).st_size
        if size <= limit:
            return stream.read(limit), False
        stream.seek(size - limit)
        raw = stream.read(limit)
    newline = raw.find(b"\n")
    return (raw[newline + 1 :] if newline >= 0 else b""), True


def _read_history(path: Path) -> tuple[list[str], bool]:
    """Read the newest bytes within the budget, returning lines and truncation state."""
    raw, truncated = read_history_tail(path, _history_max_bytes())
    return raw.decode(errors="replace").splitlines(), truncated


def _parse_zsh_history(
    lines: list[str], since_ts: float, until_ts: float
) -> list[dict]:
    entries = []
    for line in lines:
        match = re.match(r"^:\s*(\d+):\d+;(.+)", line)
        if match:
            ts = int(match.group(1))
            if since_ts <= ts <= until_ts:
                entries.append(
                    {
                        "timestamp": datetime.fromtimestamp(ts, tz=UTC).isoformat(),
                        "command": match.group(2).strip(),
                    }
                )
    return entries


def _parse_bash_history(
    lines: list[str], since_ts: float, until_ts: float
) -> list[dict]:
    entries = []
    current_ts = None
    for line in lines:
        if line.startswith("#") and line[1:].strip().isdigit():
            current_ts = int(line[1:].strip())
        elif current_ts and since_ts <= current_ts <= until_ts:
            entries.append(
                {
                    "timestamp": datetime.fromtimestamp(current_ts, tz=UTC).isoformat(),
                    "command": line.strip(),
                }
            )
            current_ts = None
    return entries


async def _git_timestamps(
    repo_path: str, since: str, until: str
) -> tuple[float, float]:
    """Convert already-normalized ISO bounds to epoch seconds."""
    del repo_path
    try:
        since_ts = datetime.fromisoformat(since).timestamp()
    except (TypeError, ValueError):
        since_ts = datetime.now(tz=UTC).timestamp() - 3600
    try:
        until_ts = datetime.fromisoformat(until).timestamp()
    except (TypeError, ValueError):
        until_ts = datetime.now(tz=UTC).timestamp()
    return since_ts, until_ts


def _history_index_enabled() -> bool:
    from git_telemetry_mcp.index.registry import index_enabled

    return index_enabled()


async def dev_activity(arguments: dict) -> str:
    since_input = arguments["since"]
    until_input = arguments.get("until")
    repo_path = arguments.get("repo_path", ".")
    resolved = await resolve_time_bounds(
        since_input, until_input, repo_path=repo_path
    )
    since = resolved["since"]
    until = resolved["until"]
    requested_history = "shell_history_path" in arguments

    history_file: Path | None = None
    history_error: str | None = None
    if requested_history:
        history_file, history_error = _validate_history_path(
            arguments.get("shell_history_path")
        )
    else:
        detected = _detect_history_file()
        if detected is None:
            history_error = "No permitted shell history file found"
        else:
            history_file, history_error = _validate_history_path(detected)

    since_ts, until_ts = await _git_timestamps(repo_path, since, until)

    shown_commands: list[dict] = []
    command_count = 0
    history_precision_warning: str | None = None
    history_bytes_truncated = False
    has_timestamps = True
    if history_file is not None:
        try:
            if _history_index_enabled():
                from git_telemetry_mcp.index.history import history_commands

                window = await asyncio.to_thread(
                    history_commands, history_file, since_ts, until_ts
                )
                shown_commands, command_count = window.commands, window.total
                history_bytes_truncated = window.truncated
                has_timestamps = window.has_timestamps
            else:
                content, history_bytes_truncated = _read_history(history_file)
                if history_file.name == ".zsh_history":
                    shell_commands = _parse_zsh_history(content, since_ts, until_ts)
                else:  # Assume bash history if not zsh.
                    has_timestamps = any(
                        line.startswith("#") and line[1:].strip().isdigit()
                        for line in content
                    )
                    shell_commands = _parse_bash_history(content, since_ts, until_ts)
                shown_commands, command_count = shell_commands[-50:], len(shell_commands)
            if history_file.name != ".zsh_history" and not has_timestamps:
                history_precision_warning = (
                    "Bash history may lack precise timestamps. "
                    "Consider setting HISTTIMEFORMAT in your .bashrc for better accuracy."
                )
        except (OSError, PermissionError):
            history_file = None
            history_error = "Unable to read history file"
            shown_commands, command_count = [], 0

    # Get git log for same period.
    log_cmd = [
        "git",
        "-C",
        repo_path,
        "log",
        "--all",
        "--format=%H|%s|%ci",
        f"--since={since}",
        f"--until={until}",
    ]
    proc = await asyncio.create_subprocess_exec(
        *log_cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    log_out, _ = await proc.communicate()

    git_events = []
    for line in log_out.decode().strip().splitlines():
        if not line:
            continue
        parts = line.split("|", 2)
        if len(parts) == 3:
            git_events.append(
                {
                    "sha": parts[0][:8],
                    "message": parts[1],
                    "date": parts[2],
                }
            )

    result: dict[str, object] = {
        "range": {"since": since, "until": until, **range_warning(resolved)},
        "shell_commands": shown_commands,  # newest 50, to avoid huge payloads
        "git_events": git_events,
        "summary": (
            f"{command_count} shell commands, {len(git_events)} git events "
            "in range"
        ),
    }
    # The serializer's path mode scrubs this field before returning it.  Keep
    # it only after a successful bounded read so rejected paths never echo.
    if history_file is not None:
        result["history_file"] = str(history_file)
    if history_error:
        result["history_error"] = history_error
    confidence = 1.0
    if history_precision_warning:
        result["history_precision_warning"] = history_precision_warning
        confidence = min(confidence, 0.8)
    if history_bytes_truncated:
        result["history_bytes_truncated"] = True
        confidence = min(confidence, 0.8)
    if history_error:
        confidence = min(confidence, 0.6)
    return serialize_telemetry_payload(
        result, repo_path=repo_path, confidence_score=confidence
    )
