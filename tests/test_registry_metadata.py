"""The MCP Registry publish job depends on these files agreeing with each other."""

import json
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _server_json() -> dict:
    return json.loads((ROOT / "server.json").read_text())


def test_versions_agree_across_release_files():
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text())
    server = _server_json()
    from git_telemetry_mcp.server import SERVER_INFO

    versions = {
        "pyproject.toml": pyproject["project"]["version"],
        "server.json": server["version"],
        "server.json packages": server["packages"][0]["version"],
        "server.py SERVER_INFO": SERVER_INFO["version"],
    }
    assert len(set(versions.values())) == 1, versions


def test_readme_has_registry_ownership_line():
    # The registry verifies the PyPI package against this exact line, and the
    # check runs against the README published in the package.
    name = _server_json()["name"]
    lines = (ROOT / "README.md").read_text().splitlines()
    assert f"mcp-name: {name}" in lines
