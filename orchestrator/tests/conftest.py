"""Every test runs against an empty Claude Code config folder.

session_start.py reads Claude Code's auto-memory index from
<config dir>/projects/<project>/memory/MEMORY.md. Without this, a test that runs the hook
would read the operator's real index, and its output would depend on whose machine runs it.
A test that needs an index sets CLAUDE_CONFIG_DIR to a folder of its own."""

import pytest


@pytest.fixture(scope="session")
def _empty_claude_config(tmp_path_factory):
    return tmp_path_factory.mktemp("claude-config")


@pytest.fixture(autouse=True)
def _no_real_claude_config(_empty_claude_config, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(_empty_claude_config))
    for name in ("CLAUDE_PROJECT_DIR", "CLAUDE_CODE_PROJECT_DIR_NAME", "CLAUDE_CODE_DISABLE_AUTO_MEMORY"):
        monkeypatch.delenv(name, raising=False)
