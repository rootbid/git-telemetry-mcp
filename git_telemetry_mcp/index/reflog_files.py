"""Read reflog files directly, matching ``git reflog --all --date=iso-strict``.

A reflog line is ``<old> <new> <name> <<email>> <epoch> <+hhmm>[\\t<message>]``.
Files are append-only between rewrites (``reflog expire``, ``gc``, branch
deletion), so ingest keeps a byte offset and re-reads a file from the start
only when its identity or first bytes change.
"""

from __future__ import annotations

import hashlib
import os
import stat
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from git_telemetry_mcp.index.store import SourceState
from git_telemetry_mcp.temporal import _event, _reflog_action

__all__ = [
    "DEFAULT_MAX_READ_BYTES",
    "HEAD_HASH_BYTES",
    "parse_reflog_line",
    "read_appended",
    "shorten_ref",
]

HEAD_HASH_BYTES = 4096
DEFAULT_MAX_READ_BYTES = 16 * 1024 * 1024
_READ_CHUNK = 1 << 20

# git's shorten_unambiguous_ref rules, most specific (shortest result) first.
_SHORTEN_RULES: tuple[tuple[str, str], ...] = (
    ("refs/remotes/", "/HEAD"),
    ("refs/remotes/", ""),
    ("refs/heads/", ""),
    ("refs/tags/", ""),
    ("refs/", ""),
)
# How git resolves a short name, used to detect ambiguity.
_RESOLVE_RULES: tuple[str, ...] = (
    "{}",
    "refs/{}",
    "refs/tags/{}",
    "refs/heads/{}",
    "refs/remotes/{}",
    "refs/remotes/{}/HEAD",
)


def shorten_ref(ref: str, known: frozenset[str] = frozenset()) -> str:
    """Shorten a full ref name the way ``%gd`` does.

    A short form is rejected when it would resolve to a different ref in
    ``known`` under an earlier git lookup rule (``v1`` with both a branch and
    a tag called ``v1``), and the next, longer form is tried.
    """
    for prefix, suffix in _SHORTEN_RULES:
        if not ref.startswith(prefix) or not ref.endswith(suffix):
            continue
        short = ref[len(prefix) : len(ref) - len(suffix)] if suffix else ref[len(prefix) :]
        if not short:
            continue
        if not any(
            rule.format(short) != ref and rule.format(short) in known
            for rule in _RESOLVE_RULES
        ):
            return short
    return ref


def _iso_strict(epoch: int, tz: str) -> tuple[datetime, str]:
    sign = -1 if tz.startswith("-") else 1
    digits = tz.lstrip("+-")
    if len(digits) != 4 or not digits.isdigit():
        raise ValueError(tz)
    offset = timedelta(hours=int(digits[:2]), minutes=int(digits[2:]))
    local = datetime.fromtimestamp(epoch, timezone(sign * offset))
    text = local.isoformat()
    if text.endswith("+00:00") and sign < 0:
        text = text[:-6] + "-00:00"
    return local.astimezone(UTC), text


def parse_reflog_line(
    line: bytes, *, ref: str, known: frozenset[str] = frozenset(), short: str | None = None
) -> dict[str, Any] | None:
    """Turn one reflog line into the event ``GitTemporalProvider`` emits."""
    text = line.decode(errors="replace").rstrip("\n")
    header, _, message = text.partition("\t")
    head = header.split(" ", 2)
    if len(head) != 3:
        return None
    _old, new, ident = head
    parts = ident.rsplit(" ", 2)
    if len(parts) != 3 or not new:
        return None
    _who, epoch_text, tz = parts
    try:
        timestamp, local_iso = _iso_strict(int(epoch_text), tz)
    except (ValueError, OverflowError, OSError):
        return None
    selector = f"{short if short is not None else shorten_ref(ref, known)}@{{{local_iso}}}"
    return _event(
        "reflog",
        timestamp,
        anchor=selector,
        action=_reflog_action(message),
        sha=new[:12],
        message=message,
        selector=selector,
    )


def _open_regular(path: Path) -> int:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise OSError(f"not a regular file: {path}")
    return fd


def _prefix_hash(fd: int, length: int) -> str:
    return hashlib.sha256(os.pread(fd, min(length, HEAD_HASH_BYTES), 0)).hexdigest()


def _suffix_hash(fd: int, length: int) -> str:
    """Hash of the last (up to ``HEAD_HASH_BYTES`` of the) ``length`` bytes."""
    size = min(length, HEAD_HASH_BYTES)
    return hashlib.sha256(os.pread(fd, size, length - size)).hexdigest()


def read_appended(
    path: Path,
    prev: SourceState | None,
    *,
    key: str,
    max_bytes: int = DEFAULT_MAX_READ_BYTES,
) -> tuple[list[bytes], SourceState, bool]:
    """Return complete lines appended since ``prev``.

    ``rewritten`` is true when the file was replaced, truncated, or the bytes
    already ingested changed (``head_hash`` and ``tail_hash`` cover the first
    and the last 4 KiB of them, so an in-place rewrite that regrows past the
    old offset is still caught); the returned lines then start from the
    beginning. A trailing line without a newline is left for the next read.
    Symlinks and non-regular files are refused.

    At most ``max_bytes`` are read per call, so a hostile or runaway file
    cannot exhaust memory. When more than that is unread, only the newest
    ``max_bytes`` are kept and ``rewritten`` is true (the older rows of this
    source are replaced, as for any rewrite). The start of the returned
    lines in the file is ``state.offset - sum(len(line))``.
    """
    fd = _open_regular(path)
    try:
        info = os.fstat(fd)
        rewritten = prev is not None and (
            prev.inode != info.st_ino
            or info.st_size < prev.offset
            or prev.head_hash != _prefix_hash(fd, prev.offset)
            or prev.tail_hash != _suffix_hash(fd, prev.offset)
        )
        start = 0 if prev is None or rewritten else prev.offset
        capped = info.st_size - start > max_bytes
        if capped:
            start = info.st_size - max_bytes
            rewritten = rewritten or prev is not None
        data = bytearray()
        position = start
        while len(data) < info.st_size - start:
            chunk = os.pread(fd, min(_READ_CHUNK, info.st_size - position), position)
            if not chunk:
                break
            data += chunk
            position += len(chunk)
        if capped:
            # The tail begins mid-line: drop the partial first line.
            first = data.find(b"\n")
            cut = first + 1 if first >= 0 else len(data)
            del data[:cut]
            start += cut
        end = data.rfind(b"\n") + 1
        if capped and end == 0 and data:
            end = len(data)  # no line structure at all (garbage): consume it
        lines = bytes(data[:end]).splitlines(keepends=True)
        new_offset = start + end
        state = SourceState(
            path=key,
            inode=info.st_ino,
            size=info.st_size,
            mtime_ns=info.st_mtime_ns,
            offset=new_offset,
            head_hash=_prefix_hash(fd, new_offset),
            tail_hash=_suffix_hash(fd, new_offset),
        )
        return lines, state, rewritten
    finally:
        os.close(fd)
