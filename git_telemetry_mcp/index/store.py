"""SQLite event store behind the Phase 3 index.

The store is derivable acceleration, never authoritative state: anything
unexpected (a corrupt file, another schema version, a different scrub
configuration) deletes it and starts empty, and the next sync refills it.

Every row is scrubbed before it is written (``make_event_row``), so the file
never holds text the serializer gate would have redacted.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from git_telemetry_mcp.privacy import scrub_data

__all__ = ["SCHEMA_VERSION", "EventRow", "IndexStore", "SourceState", "make_event_row"]

SCHEMA_VERSION = "3"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sources (
    path TEXT PRIMARY KEY,
    inode INTEGER NOT NULL,
    size INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL,
    offset INTEGER NOT NULL,
    head_hash TEXT NOT NULL,
    tail_hash TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    ts REAL NOT NULL,
    type TEXT NOT NULL,
    source TEXT NOT NULL,
    seq INTEGER NOT NULL,
    action TEXT,
    key TEXT,
    payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_ts ON events (ts DESC, seq DESC, id DESC);
CREATE INDEX IF NOT EXISTS events_action ON events (type, action, ts DESC, seq DESC, id DESC);
CREATE INDEX IF NOT EXISTS events_source ON events (source);
-- Commits are keyed by object id; concurrent writers (two server processes
-- on one repository) must not insert the same commit twice.
CREATE UNIQUE INDEX IF NOT EXISTS events_key ON events (type, key) WHERE key IS NOT NULL;
"""

_ORDER = "ORDER BY ts DESC, seq DESC, id DESC"


@dataclass(frozen=True)
class EventRow:
    ts: float
    type: str
    source: str
    seq: int
    action: str | None
    key: str | None
    payload: dict[str, Any]


@dataclass(frozen=True)
class SourceState:
    """How far an append-only file has been ingested.

    ``head_hash`` and ``tail_hash`` fingerprint the first and the last bytes
    (up to 4 KiB each) of what was ingested, so an in-place rewrite that
    happens to grow past ``offset`` is still detected.
    """

    path: str
    inode: int
    size: int
    mtime_ns: int
    offset: int
    head_hash: str
    tail_hash: str = ""


def make_event_row(event: dict[str, Any], *, source: str, seq: int) -> EventRow:
    """Scrub ``event`` exactly as the serializer gate would, then wrap it.

    This is the only way sync code builds rows, so nothing unscrubbed reaches
    disk. ``key`` holds a commit's full object id (hex, never secret) so the
    commit set can be diffed incrementally; other types store no raw key.
    """
    ts = datetime.fromisoformat(event["timestamp"]).timestamp()
    key = event.get("anchor") if event.get("type") == "commit" else None
    scrubbed = scrub_data(event, include_paths=True)
    return EventRow(
        ts=ts,
        type=str(event["type"]),
        source=source,
        seq=seq,
        action=scrubbed.get("action"),
        key=key,
        payload=scrubbed,
    )


def _secure_directory(directory: Path) -> None:
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = directory.lstat()
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise OSError(f"index directory is not a real directory: {directory}")
    if info.st_uid != os.getuid():
        raise OSError("index directory is owned by another user")
    if stat.S_IMODE(info.st_mode) != 0o700:
        directory.chmod(0o700)


def _secure_file(path: Path) -> None:
    """Create ``path`` 0600 before SQLite opens it; SQLite copies the mode to
    its -wal and -shm companions."""
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        os.close(fd)
    except FileExistsError:
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            raise OSError(f"index file is not a regular file: {path}") from None
        if stat.S_IMODE(info.st_mode) != 0o600:
            path.chmod(0o600)


def _remove_database(path: Path) -> None:
    for suffix in ("", "-wal", "-shm", "-journal"):
        try:
            Path(f"{path}{suffix}").unlink()
        except FileNotFoundError:
            pass


class IndexStore:
    """Thread-safe wrapper over one SQLite file (or ``:memory:``)."""

    def __init__(self, conn: sqlite3.Connection, path: Path | None) -> None:
        self._conn = conn
        self._lock = threading.Lock()
        self.path = path
        self.trimmed_before = 0.0
        row = conn.execute("SELECT value FROM meta WHERE key = 'trimmed_before'").fetchone()
        if row:
            try:
                self.trimmed_before = float(row[0])
            except ValueError:
                self.trimmed_before = 0.0

    @property
    def persistent(self) -> bool:
        return self.path is not None

    # --- lifecycle -----------------------------------------------------

    @classmethod
    def open(
        cls, path: Path | None, *, git_dir: str, scrub_fingerprint: str
    ) -> IndexStore:
        expected = {
            "schema_version": SCHEMA_VERSION,
            # Hashed: an absolute path can contain names that are secrets.
            "git_dir": hashlib.sha256(git_dir.encode("utf-8")).hexdigest(),
            "scrub_fingerprint": scrub_fingerprint,
        }
        if path is None:
            return cls._initialise(cls._connect(":memory:"), None, expected)
        _secure_directory(path.parent)
        for attempt in range(2):
            _secure_file(path)
            try:
                conn = cls._connect(str(path))
                meta = cls._read_meta(conn)
                if meta and any(meta.get(k) != v for k, v in expected.items()):
                    conn.close()
                    raise sqlite3.DatabaseError("index metadata mismatch")
                return cls._initialise(conn, path, expected)
            except sqlite3.DatabaseError:
                if attempt:
                    raise
                _remove_database(path)
        raise AssertionError("unreachable")

    @staticmethod
    def _connect(target: str) -> sqlite3.Connection:
        conn = sqlite3.connect(target, check_same_thread=False, isolation_level=None)
        conn.execute("PRAGMA busy_timeout=2000")
        if target != ":memory:":
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    @staticmethod
    def _read_meta(conn: sqlite3.Connection) -> dict[str, str]:
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='meta'"
        ).fetchone()
        if not exists:
            return {}
        return dict(conn.execute("SELECT key, value FROM meta").fetchall())

    @classmethod
    def _initialise(
        cls, conn: sqlite3.Connection, path: Path | None, meta: dict[str, str]
    ) -> IndexStore:
        conn.executescript(_SCHEMA)
        conn.executemany(
            "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", meta.items()
        )
        return cls(conn, path)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # --- writes --------------------------------------------------------

    def _insert(self, rows: list[EventRow]) -> None:
        self._conn.executemany(
            "INSERT OR IGNORE INTO events (ts, type, source, seq, action, key, payload)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                (r.ts, r.type, r.source, r.seq, r.action, r.key,
                 json.dumps(r.payload, separators=(",", ":")))
                for r in rows
            ],
        )

    def upsert_events(self, rows: list[EventRow]) -> None:
        if not rows:
            return
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            self._insert(rows)

    def commit_source(
        self,
        expected: SourceState | None,
        state: SourceState,
        rows: list[EventRow],
        *,
        replace: bool,
    ) -> bool:
        """Atomically ingest one source's new rows and advance its offset.

        Compare-and-set on the stored source state: if another process
        advanced it since ``expected`` was read, nothing is written and False
        is returned (that process already ingested the same lines). With
        ``replace`` the source's existing rows are dropped first (first
        ingest or a rewritten file).
        """
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            row = self._conn.execute(
                "SELECT * FROM sources WHERE path = ?", (state.path,)
            ).fetchone()
            current = SourceState(*row) if row else None
            if current != expected:
                return False
            if replace:
                self._conn.execute("DELETE FROM events WHERE source = ?", (state.path,))
            self._insert(rows)
            self._conn.execute(
                "INSERT OR REPLACE INTO sources VALUES (?, ?, ?, ?, ?, ?, ?)",
                (state.path, state.inode, state.size, state.mtime_ns, state.offset, state.head_hash, state.tail_hash),
            )
            return True

    def delete_source(self, source: str) -> None:
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            self._conn.execute("DELETE FROM events WHERE source = ?", (source,))
            self._conn.execute("DELETE FROM sources WHERE path = ?", (source,))

    def replace_type(self, type_: str, rows: list[EventRow]) -> None:
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            self._conn.execute("DELETE FROM events WHERE type = ?", (type_,))
            self._insert(rows)

    def delete_keys(self, type_: str, keys: set[str]) -> None:
        if not keys:
            return
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            self._conn.executemany(
                "DELETE FROM events WHERE type = ? AND key = ?",
                [(type_, key) for key in keys],
            )

    def put_source(self, state: SourceState) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO sources VALUES (?, ?, ?, ?, ?, ?, ?)",
                (state.path, state.inode, state.size, state.mtime_ns, state.offset, state.head_hash, state.tail_hash),
            )

    def trim(
        self, max_events: int, types: tuple[str, ...] = ("reflog", "stash")
    ) -> int:
        """Drop the oldest rows of ``types`` beyond ``max_events``.

        Only high-volume, unbounded types are trimmed (commits and branches
        are bounded at ingest, and trimming them would make every ref change
        look like new commits). The newest timestamp ever dropped is kept as
        a watermark so ``window`` can report that an old window is
        incomplete instead of returning it empty.
        """
        marks = ",".join("?" * len(types))
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            (count,) = self._conn.execute(
                f"SELECT COUNT(*) FROM events WHERE type IN ({marks})", types
            ).fetchone()
            excess = count - max(0, max_events)
            if excess <= 0:
                return 0
            doomed = self._conn.execute(
                f"SELECT id, ts FROM events WHERE type IN ({marks})"
                " ORDER BY ts ASC, seq ASC, id ASC LIMIT ?",
                (*types, excess),
            ).fetchall()
            self._conn.executemany("DELETE FROM events WHERE id = ?", [(r[0],) for r in doomed])
            newest = max(r[1] for r in doomed)
            if newest > self.trimmed_before:
                self.trimmed_before = newest
                self._conn.execute(
                    "INSERT OR REPLACE INTO meta (key, value) VALUES ('trimmed_before', ?)",
                    (repr(newest),),
                )
            return excess

    def set_meta(self, key: str, value: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, value)
            )

    # --- reads ---------------------------------------------------------

    def get_meta(self, key: str) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM meta WHERE key = ?", (key,)
            ).fetchone()
        return row[0] if row else None

    def window(
        self, since: datetime, until: datetime, limit: int
    ) -> tuple[list[dict[str, Any]], bool]:
        """Events with ``since <= ts <= until``, newest first, at most ``limit``."""
        with self._lock:
            rows = self._conn.execute(
                f"SELECT payload FROM events WHERE ts >= ? AND ts <= ? {_ORDER} LIMIT ?",
                (_epoch(since), _epoch(until), max(0, limit) + 1),
            ).fetchall()
        # A window reaching back into trimmed history is incomplete.
        truncated = len(rows) > limit or _epoch(since) <= self.trimmed_before
        return [json.loads(row[0]) for row in rows[:limit]], truncated

    def count_between(self, since: datetime, until: datetime) -> int:
        with self._lock:
            (count,) = self._conn.execute(
                "SELECT COUNT(*) FROM events WHERE ts >= ? AND ts <= ?",
                (_epoch(since), _epoch(until)),
            ).fetchone()
        return int(count)

    def _nth(self, where: str, params: tuple[Any, ...], n: int) -> dict[str, Any] | None:
        if n < 1:
            return None
        with self._lock:
            row = self._conn.execute(
                f"SELECT payload FROM events WHERE {where} {_ORDER} LIMIT 1 OFFSET ?",
                (*params, n - 1),
            ).fetchone()
        return json.loads(row[0]) if row else None

    def nth_reflog(
        self, action: str, n: int, source: str | None = None
    ) -> dict[str, Any] | None:
        if source is None:
            return self._nth("type = 'reflog' AND action = ?", (action,), n)
        return self._nth(
            "type = 'reflog' AND action = ? AND source = ?", (action, source), n
        )

    def nth_commit(self, n: int) -> dict[str, Any] | None:
        return self._nth("type = 'commit'", (), n)

    def max_seq(self, type_: str) -> int:
        with self._lock:
            (value,) = self._conn.execute(
                "SELECT COALESCE(MAX(seq), 0) FROM events WHERE type = ?", (type_,)
            ).fetchone()
        return int(value)

    def keys_of_type(self, type_: str) -> set[str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT key FROM events WHERE type = ? AND key IS NOT NULL", (type_,)
            ).fetchall()
        return {row[0] for row in rows}

    def get_source(self, path: str) -> SourceState | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM sources WHERE path = ?", (path,)
            ).fetchone()
        return SourceState(*row) if row else None

    def sources(self) -> dict[str, SourceState]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM sources").fetchall()
        return {row[0]: SourceState(*row) for row in rows}

    def stats(self) -> dict[str, int]:
        with self._lock:
            (rows,) = self._conn.execute("SELECT COUNT(*) FROM events").fetchone()
            (sources,) = self._conn.execute("SELECT COUNT(*) FROM sources").fetchone()
            (pages,) = self._conn.execute("PRAGMA page_count").fetchone()
            (page_size,) = self._conn.execute("PRAGMA page_size").fetchone()
        return {"rows": rows, "sources": sources, "bytes": pages * page_size}


def _epoch(value: datetime) -> float:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.timestamp()
