"""Parse ``git status --porcelain=v2`` output.

Entries carry a fixed number of space-separated fields before the path, so the
path is whatever follows them, spaces included. Splitting on all whitespace
and taking the last field truncated paths such as ``docs/release notes.md``.
"""

import re
from typing import NamedTuple

_ESCAPES = {"a": 7, "b": 8, "t": 9, "n": 10, "v": 11, "f": 12, "r": 13, '"': 34, "\\": 92}
_ESCAPE = re.compile(r'\\([0-7]{3}|[abtnvfr"\\])')


def unquote_path(path: str) -> str:
    """Undo Git's C-style quoting of paths with special or non-ASCII bytes.

    Git prints ``données`` as ``"donn\\303\\251es"``. Decoding the bytes with
    ``errors="replace"`` keeps names that are not valid UTF-8 from raising.
    """
    if len(path) < 2 or not (path.startswith('"') and path.endswith('"')):
        return path
    out = bytearray()
    body = path[1:-1]
    index = 0
    for match in _ESCAPE.finditer(body):
        out += body[index : match.start()].encode("utf-8", errors="surrogateescape")
        token = match.group(1)
        out.append(int(token, 8) if len(token) == 3 else _ESCAPES[token])
        index = match.end()
    out += body[index:].encode("utf-8", errors="surrogateescape")
    return out.decode("utf-8", errors="replace")

# Fields before the path, per entry type (git-status(1), "Porcelain Format Version 2").
_FIELDS_BEFORE_PATH = {"1": 8, "2": 9, "u": 10}


class StatusEntry(NamedTuple):
    kind: str  # "1" changed, "2" renamed/copied, "u" unmerged, "?" untracked, "!" ignored
    xy: str  # index and worktree status letters; "??" or "!!" for untracked/ignored
    path: str


def parse_porcelain_v2(text: str) -> list[StatusEntry]:
    entries: list[StatusEntry] = []
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        kind = line[0]
        if kind in ("?", "!"):
            entries.append(StatusEntry(kind, kind * 2, unquote_path(line[2:])))
            continue
        count = _FIELDS_BEFORE_PATH.get(kind)
        if count is None:
            continue
        fields = line.split(" ", count)
        if len(fields) <= count:
            continue
        path = fields[count]
        if kind == "2":
            path = path.split("\t", 1)[0]  # "<path>\t<origPath>"
        entries.append(StatusEntry(kind, fields[1], unquote_path(path)))
    return entries
