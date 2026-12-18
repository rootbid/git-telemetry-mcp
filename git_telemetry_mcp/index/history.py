"""Incremental, in-memory index of shell history for ``dev_activity``.

Shell history is the most sensitive data this server reads, and scrubbing is
defense in depth rather than a guarantee, so unlike the git index this one is
never written to disk: it lives for the life of the process. What it saves is
re-reading and re-parsing up to ``GIT_TELEMETRY_MAX_HISTORY_BYTES`` on every
call; appended commands are parsed once.

Parsing matches ``dev_activity._parse_zsh_history`` / ``_parse_bash_history``
on the same bytes (see the parity tests).
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
import threading
from collections import OrderedDict
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from git_telemetry_mcp.index.store import EventRow, IndexStore, make_event_row
from git_telemetry_mcp.privacy import scrub_fingerprint
from git_telemetry_mcp.tools.dev_activity import _history_max_bytes

__all__ = ["HistoryWindow", "history_commands", "last_ingest_lines", "reset"]

SHOWN_COMMANDS = 50
_MAX_ROWS = 100_000
_MAX_FILES = 4
_HEAD_BYTES = 4096
_ZSH_RE = re.compile(r"^:\s*(\d+):\d+;(.+)")


@dataclass(frozen=True)
class HistoryWindow:
    commands: list[dict[str, Any]]  # newest SHOWN_COMMANDS in the window, oldest first
    total: int  # matching commands in the window
    truncated: bool  # the file was larger than the byte budget at first read
    has_timestamps: bool


@dataclass
class _Entry:
    kind: str
    fingerprint: str
    store: IndexStore
    inode: int = -1
    size: int = 0
    mtime_ns: int = 0
    offset: int = 0
    head_hash: str = ""
    truncated: bool = False
    has_timestamps: bool = False
    next_seq: int = 0


_CACHE: OrderedDict[str, _Entry] = OrderedDict()
_LOCK = threading.Lock()
_last_ingest_lines = 0


def reset() -> None:
    with _LOCK:
        _CACHE.clear()


def last_ingest_lines() -> int:
    """Lines parsed by the most recent call (0 when nothing changed)."""
    return _last_ingest_lines


def _is_bash_timestamp(line: str) -> bool:
    return line.startswith("#") and line[1:].strip().isdigit()


def _row(entry: _Entry, ts: int, command: str) -> EventRow:
    entry.next_seq += 1
    event = {
        "type": "shell",
        "timestamp": datetime.fromtimestamp(ts, tz=UTC).isoformat(),
        "command": command,
    }
    return make_event_row(event, source="history", seq=entry.next_seq)


def _parse(entry: _Entry, text: str) -> list[EventRow]:
    rows: list[EventRow] = []
    if entry.kind == "zsh":
        for line in text.splitlines():
            match = _ZSH_RE.match(line)
            if match:
                rows.append(_row(entry, int(match.group(1)), match.group(2).strip()))
        return rows
    current_ts: int | None = None
    for line in text.splitlines():
        if _is_bash_timestamp(line):
            current_ts = int(line[1:].strip())
            entry.has_timestamps = True
        elif current_ts:
            rows.append(_row(entry, current_ts, line.strip()))
            current_ts = None
    return rows


def _complete_records(entry: _Entry, data: bytes) -> int:
    """Length of ``data`` that ends on a complete record.

    A trailing partial line waits for the next read. For bash, a trailing
    ``#<epoch>`` line waits too: its command has not been written yet.
    """
    end = data.rfind(b"\n") + 1
    if entry.kind == "bash" and end:
        last_start = data.rfind(b"\n", 0, end - 1) + 1
        last = data[last_start:end].decode(errors="replace")
        if _is_bash_timestamp(last.rstrip("\n")):
            end = last_start
    return end


def _prefix_hash(fd: int, length: int) -> str:
    return hashlib.sha256(os.pread(fd, min(length, _HEAD_BYTES), 0)).hexdigest()


def _sync(path: Path, max_bytes: int) -> _Entry:
    global _last_ingest_lines
    key = os.path.realpath(path)
    kind = "zsh" if path.name == ".zsh_history" else "bash"
    fingerprint = scrub_fingerprint()
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OSError("history is not a regular file")
        entry = _CACHE.get(key)
        if entry is not None and (entry.kind, entry.fingerprint) != (kind, fingerprint):
            entry = None
        if entry is not None and (entry.inode, entry.size, entry.mtime_ns) == (
            info.st_ino, info.st_size, info.st_mtime_ns,
        ):
            _CACHE.move_to_end(key)
            _last_ingest_lines = 0
            return entry
        rewritten = entry is not None and (
            entry.inode != info.st_ino
            or info.st_size < entry.offset
            or entry.head_hash != _prefix_hash(fd, entry.offset)
        )
        # More unread bytes than the budget (a huge append): re-seed from the
        # tail like a first read, so the byte budget bounds every call.
        oversized = entry is not None and info.st_size - entry.offset > max_bytes
        if entry is None or rewritten or oversized:
            store = IndexStore.open(None, git_dir="shell-history", scrub_fingerprint=fingerprint)
            entry = _Entry(kind=kind, fingerprint=fingerprint, store=store)
            start = max(0, info.st_size - max_bytes)
            data = os.pread(fd, info.st_size - start, start)
            if start:
                entry.truncated = True
                newline = data.find(b"\n")
                cut = newline + 1 if newline >= 0 else len(data)
                data, start = data[cut:], start + cut
        else:
            start = entry.offset
            data = os.pread(fd, max(0, info.st_size - start), start)
        end = _complete_records(entry, data)
        text = data[:end].decode(errors="replace")
        rows = _parse(entry, text)
        entry.store.upsert_events(rows)
        entry.store.trim(_MAX_ROWS, types=("shell",))
        entry.offset = start + end
        entry.inode, entry.size, entry.mtime_ns = info.st_ino, info.st_size, info.st_mtime_ns
        entry.head_hash = _prefix_hash(fd, entry.offset)
        _last_ingest_lines = text.count("\n")
        _CACHE[key] = entry
        _CACHE.move_to_end(key)
        while len(_CACHE) > _MAX_FILES:
            _CACHE.popitem(last=False)
        return entry
    finally:
        os.close(fd)


def history_commands(
    path: Path, since_ts: float, until_ts: float, *, max_bytes: int | None = None
) -> HistoryWindow:
    """Commands with ``since_ts <= time <= until_ts`` from ``path``."""
    budget = _history_max_bytes() if max_bytes is None else max_bytes
    since = datetime.fromtimestamp(since_ts, tz=UTC)
    until = datetime.fromtimestamp(until_ts, tz=UTC)
    with _LOCK:
        entry = _sync(path, budget)
        newest, _ = entry.store.window(since, until, SHOWN_COMMANDS)
        total = entry.store.count_between(since, until)
    commands = [
        {"timestamp": row["timestamp"], "command": row["command"]} for row in reversed(newest)
    ]
    return HistoryWindow(
        commands=commands,
        total=total,
        truncated=entry.truncated,
        has_timestamps=entry.has_timestamps,
    )
