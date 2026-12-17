"""Phase 3 exit gate: warm temporal queries answer in p95 < 50 ms.

Run with ``uv run pytest -m bench``. Excluded from the default run.
"""

import json

import pytest
from synthetic_repo import build_synthetic_repo, p95_ms

from git_telemetry_mcp.temporal import resolve_time_range
from git_telemetry_mcp.tools.git_timeline import git_timeline
from git_telemetry_mcp.tools.session_timeline import get_session_timeline

pytestmark = pytest.mark.bench

BUDGET_MS = 50.0


@pytest.fixture(scope="module")
def big_repo(tmp_path_factory):
    return build_synthetic_repo(tmp_path_factory.mktemp("bench"))


@pytest.fixture(autouse=True)
def _allow_repo(monkeypatch, big_repo):
    monkeypatch.setenv("GIT_TELEMETRY_ALLOWED_ROOTS", str(big_repo.parent))


async def test_synthetic_repo_shape(big_repo):
    payload = json.loads(
        await git_timeline({"since": "last 24h", "repo_path": str(big_repo)})
    )
    # 100k entries over 730 days is about 137 a day.
    assert 100 <= len(payload["data"]["reflog"]) <= 200


async def test_git_timeline_warm_p95_under_50ms(big_repo):
    p95 = await p95_ms(
        lambda: git_timeline({"since": "last 24h", "repo_path": str(big_repo)})
    )
    print(f"git_timeline p95={p95:.1f}ms")
    assert p95 < BUDGET_MS


async def test_session_timeline_warm_p95_under_50ms(big_repo):
    p95 = await p95_ms(
        lambda: get_session_timeline({"since": "last 24h", "repo_path": str(big_repo)})
    )
    print(f"session_timeline p95={p95:.1f}ms")
    assert p95 < BUDGET_MS


async def test_ordinal_resolution_warm_p95_under_50ms(big_repo):
    p95 = await p95_ms(
        lambda: resolve_time_range("3 checkouts ago", repo_path=str(big_repo))
    )
    print(f"ordinal p95={p95:.1f}ms")
    assert p95 < BUDGET_MS
