"""Phase 3 index store: scrubbed, bounded, self-healing SQLite event table."""

import sqlite3
import stat
from datetime import UTC, datetime, timedelta

from git_telemetry_mcp.index.store import IndexStore, SourceState, make_event_row
from git_telemetry_mcp.privacy import scrub_fingerprint
from git_telemetry_mcp.temporal import _event

T0 = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
FP = scrub_fingerprint()


def _reflog(seconds: int, seq: int, action: str = "checkout", message: str = "m"):
    event = _event(
        "reflog",
        T0 + timedelta(seconds=seconds),
        anchor=f"HEAD@{{{seq}}}",
        action=action,
        sha="abc123abc123",
        message=message,
        selector=f"HEAD@{{{seq}}}",
    )
    return make_event_row(event, source="logs/HEAD", seq=seq)


def _open(tmp_path, fingerprint=FP, name="idx.sqlite3"):
    return IndexStore.open(tmp_path / "cache" / name, git_dir="/repo/.git", scrub_fingerprint=fingerprint)


def test_window_orders_newest_first_with_seq_tiebreak(tmp_path):
    store = _open(tmp_path)
    store.upsert_events([_reflog(0, 1), _reflog(10, 2), _reflog(10, 3), _reflog(20, 4)])
    events, truncated = store.window(T0, T0 + timedelta(seconds=15), limit=100)
    assert [e["selector"] for e in events] == ["HEAD@{3}", "HEAD@{2}", "HEAD@{1}"]
    assert truncated is False


def test_window_bounds_are_inclusive(tmp_path):
    store = _open(tmp_path)
    store.upsert_events([_reflog(0, 1), _reflog(10, 2)])
    events, _ = store.window(T0, T0 + timedelta(seconds=10), limit=100)
    assert len(events) == 2


def test_window_truncates_at_limit(tmp_path):
    store = _open(tmp_path)
    store.upsert_events([_reflog(i, i) for i in range(10)])
    events, truncated = store.window(T0, T0 + timedelta(hours=1), limit=3)
    assert [e["selector"] for e in events] == ["HEAD@{9}", "HEAD@{8}", "HEAD@{7}"]
    assert truncated is True


def test_nth_reflog_by_action(tmp_path):
    store = _open(tmp_path)
    store.upsert_events(
        [_reflog(0, 1, "checkout"), _reflog(5, 2, "commit"), _reflog(10, 3, "checkout")]
    )
    assert store.nth_reflog("checkout", 1)["selector"] == "HEAD@{3}"
    assert store.nth_reflog("checkout", 2)["selector"] == "HEAD@{1}"
    assert store.nth_reflog("checkout", 3) is None


def test_nth_commit_and_commit_keys(tmp_path):
    store = _open(tmp_path)
    rows = [
        make_event_row(
            _event("commit", T0 + timedelta(seconds=i), anchor=f"{i:040d}", sha=f"{i:012d}", message=f"c{i}"),
            source="commits",
            seq=0,
        )
        for i in range(3)
    ]
    store.upsert_events(rows)
    assert store.nth_commit(1)["anchor"] == f"{2:040d}"
    assert store.keys_of_type("commit") == {f"{i:040d}" for i in range(3)}
    store.delete_keys("commit", {f"{0:040d}"})
    assert store.keys_of_type("commit") == {f"{i:040d}" for i in (1, 2)}


def test_replace_type_swaps_rows(tmp_path):
    store = _open(tmp_path)
    branch = lambda name: make_event_row(
        _event("branch", T0, anchor=name, sha="a" * 12, branch=name), source="branches", seq=0
    )
    store.replace_type("branch", [branch("main"), branch("dev")])
    store.replace_type("branch", [branch("main")])
    events, _ = store.window(T0, T0, limit=10)
    assert [e["anchor"] for e in events] == ["main"]


def test_delete_source_removes_only_that_source(tmp_path):
    store = _open(tmp_path)
    store.upsert_events([_reflog(0, 1)])
    other = make_event_row(
        _event("reflog", T0, anchor="main@{0}", action="commit", message="x"), source="logs/refs/heads/main", seq=1
    )
    store.upsert_events([other])
    store.put_source(SourceState("logs/HEAD", 1, 2, 3, 4, "h"))
    store.delete_source("logs/HEAD")
    events, _ = store.window(T0, T0 + timedelta(hours=1), limit=10)
    assert [e["anchor"] for e in events] == ["main@{0}"]
    assert store.get_source("logs/HEAD") is None


def test_source_state_roundtrip(tmp_path):
    store = _open(tmp_path)
    state = SourceState("logs/HEAD", 11, 22, 33, 44, "hash")
    store.put_source(state)
    assert store.get_source("logs/HEAD") == state
    assert store.sources() == {"logs/HEAD": state}


def test_trim_drops_oldest(tmp_path):
    store = _open(tmp_path)
    store.upsert_events([_reflog(i, i) for i in range(10)])
    assert store.trim(4) == 6
    events, _ = store.window(T0, T0 + timedelta(hours=1), limit=100)
    assert [e["selector"] for e in events] == ["HEAD@{9}", "HEAD@{8}", "HEAD@{7}", "HEAD@{6}"]


def test_persists_across_reopen(tmp_path):
    store = _open(tmp_path)
    store.upsert_events([_reflog(0, 1)])
    store.close()
    assert _open(tmp_path).stats()["rows"] == 1


def test_schema_version_mismatch_recreates(tmp_path):
    store = _open(tmp_path)
    store.upsert_events([_reflog(0, 1)])
    store.close()
    path = tmp_path / "cache" / "idx.sqlite3"
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE meta SET value='0' WHERE key='schema_version'")
    assert _open(tmp_path).stats()["rows"] == 0


def test_git_dir_mismatch_recreates(tmp_path):
    store = _open(tmp_path)
    store.upsert_events([_reflog(0, 1)])
    store.close()
    other = IndexStore.open(tmp_path / "cache" / "idx.sqlite3", git_dir="/other/.git", scrub_fingerprint=FP)
    assert other.stats()["rows"] == 0


def test_scrub_config_change_rebuilds(tmp_path):
    store = _open(tmp_path)
    store.upsert_events([_reflog(0, 1)])
    store.close()
    assert _open(tmp_path, fingerprint="different").stats()["rows"] == 0


def test_scrub_fingerprint_tracks_configured_patterns(monkeypatch):
    before = scrub_fingerprint()
    monkeypatch.setenv("GIT_TELEMETRY_EXCLUDE_PATTERNS", r"internal-[0-9]+")
    assert scrub_fingerprint() != before


def test_corrupt_file_recreates(tmp_path):
    path = tmp_path / "cache" / "idx.sqlite3"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"this is not a database" * 100)
    store = IndexStore.open(path, git_dir="/repo/.git", scrub_fingerprint=FP)
    assert store.stats()["rows"] == 0
    store.upsert_events([_reflog(0, 1)])
    assert store.stats()["rows"] == 1


def test_file_modes_0600_dir_0700(tmp_path):
    store = _open(tmp_path)
    store.upsert_events([_reflog(0, 1)])
    directory = tmp_path / "cache"
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    for child in directory.iterdir():
        assert stat.S_IMODE(child.stat().st_mode) == 0o600, child.name


def test_lax_existing_directory_is_tightened(tmp_path):
    directory = tmp_path / "cache"
    directory.mkdir(mode=0o777)
    directory.chmod(0o777)
    _open(tmp_path)
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700


def test_rows_are_scrubbed_at_rest(tmp_path):
    token = "ghp_" + "Z" * 36
    store = _open(tmp_path)
    store.upsert_events([_reflog(0, 1, message=f"commit: leak {token}")])
    store.close()
    raw = b"".join(p.read_bytes() for p in (tmp_path / "cache").iterdir())
    assert token.encode() not in raw
    events, _ = _open(tmp_path).window(T0, T0, limit=1)
    assert "[REDACTED_SECRET]" in events[0]["message"]


def test_paths_are_scrubbed_at_rest(tmp_path):
    store = _open(tmp_path)
    store.upsert_events([_reflog(0, 1, message="commit: touched /home/alice/secret-notes.txt")])
    events, _ = store.window(T0, T0, limit=1)
    assert "/home/alice" not in events[0]["message"]


def test_memory_store_when_path_is_none():
    store = IndexStore.open(None, git_dir="/repo/.git", scrub_fingerprint=FP)
    store.upsert_events([_reflog(0, 1)])
    assert store.stats()["rows"] == 1
    assert store.persistent is False
