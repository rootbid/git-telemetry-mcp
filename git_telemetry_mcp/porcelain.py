"""Parse ``git status --porcelain=v2`` output.

Entries carry a fixed number of space-separated fields before the path, so the
path is whatever follows them, spaces included. Splitting on all whitespace
and taking the last field truncated paths such as ``docs/release notes.md``.
"""

from typing import NamedTuple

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
            entries.append(StatusEntry(kind, kind * 2, line[2:]))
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
        entries.append(StatusEntry(kind, fields[1], path))
    return entries
