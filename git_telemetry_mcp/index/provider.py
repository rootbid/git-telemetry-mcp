"""``TemporalProvider`` backed by the persistent index."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

from git_telemetry_mcp.index.store import IndexStore
from git_telemetry_mcp.temporal import _MAX_EVENTS, GitTemporalProvider

__all__ = ["IndexedTemporalProvider"]

_FAR_PAST = datetime(1970, 1, 1, tzinfo=UTC)
_FAR_FUTURE = datetime(9999, 1, 1, tzinfo=UTC)


class IndexedTemporalProvider:
    """Answers chronology from an already-synced ``IndexStore``.

    Revision and ref lookups (``HEAD~3``, ``since v1.2``) are single cheap git
    calls and stay on the subprocess provider.
    """

    def __init__(
        self,
        repo_path: str,
        store: IndexStore,
        index_state: str,
        head_source: str | None = None,
    ) -> None:
        self.repo_path = repo_path
        # Reflog ordinals count this worktree's HEAD log only, like
        # GitTemporalProvider.ordinal; branch logs repeat the same movements.
        self._head_source = head_source
        self.index_state = index_state
        self._store = store
        self._git = GitTemporalProvider(repo_path)

    async def events(self) -> list[dict[str, Any]]:
        events, _ = await self.events_between(_FAR_PAST, _FAR_FUTURE)
        return events

    async def events_between(
        self, since: datetime, until: datetime
    ) -> tuple[list[dict[str, Any]], bool]:
        return await asyncio.to_thread(self._store.window, since, until, _MAX_EVENTS)

    async def ordinal(self, count: int, action: str) -> dict[str, Any] | None:
        if action == "commit":
            return await asyncio.to_thread(self._store.nth_commit, count)
        return await asyncio.to_thread(
            self._store.nth_reflog, action, count, self._head_source
        )

    async def revision_timestamp(self, revision: str) -> tuple[str, str] | None:
        return await self._git.revision_timestamp(revision)

    async def ref_timestamp(self, ref: str) -> tuple[str, str] | None:
        return await self._git.ref_timestamp(ref)
