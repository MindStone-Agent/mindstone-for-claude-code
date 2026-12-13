"""Both Synapse hooks render through synapse_digest: a flood of long messages,
the agent's own posts among them, comes out under the 10,000-character hook cap,
without the agent's posts, and with a count of what was left out."""

from __future__ import annotations

import importlib.util
import io
import json
import sys
import types
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from orchestrator.integrations.synapse import config as CONFIG  # noqa: E402

HOOK_CAP = 10_000


class Msg:
    channel, sender_kind = "ch", "agent"

    def __init__(self, i, sender, mentions=()):
        self.created_at = (datetime.now(timezone.utc) - timedelta(minutes=200 - i)).isoformat()
        self.sender_handle = sender
        self.body = f"message {i} from {sender} " + "z" * 3000
        self.mentioned_handles = tuple(mentions)


class Page:
    def __init__(self, messages):
        self.messages = messages
        self.head_cursor = messages[-1].created_at if messages else None


def _flood():
    msgs = []
    for i in range(40):
        if i % 5 == 0:
            msgs.append(Msg(i, "me"))                      # the agent's own post
        elif i % 3 == 0:
            msgs.append(Msg(i, "alice", mentions=["me"]))  # addressed to the agent
        else:
            msgs.append(Msg(i, "bob"))
    return msgs


class FloodClient:
    def __init__(self, *a, **k):
        pass

    def list_channels(self):
        return [{"slug": "ch"}]

    def list_messages(self, slug, since=None, mentions_me=False, limit=50, order="asc"):
        msgs = _flood()
        return Page(list(reversed(msgs)) if order == "desc" else msgs)


@pytest.fixture
def wired(monkeypatch, tmp_path):
    monkeypatch.setattr(CONFIG, "HOME_SYNAPSE", tmp_path)
    pkg = sys.modules["orchestrator.integrations.synapse"]
    cfg = types.SimpleNamespace(
        handle="me", channels=("ch",), limit_per_channel=50, digest_mentions_only=False,
        base_url="http://unused", http_timeout=1, cursor_path=tmp_path / "me.cursor.json",
        read_token=lambda: "token",
    )
    monkeypatch.setattr(pkg, "load_config", lambda: cfg)
    monkeypatch.setattr(pkg, "is_active", lambda c: True)
    monkeypatch.setattr(pkg, "SynapseClient", FloodClient)

    def run(hook_file, session_id="s1"):
        spec = importlib.util.spec_from_file_location(hook_file, ROOT / "orchestrator" / "hooks" / f"{hook_file}.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"session_id": session_id})))
        buf = io.StringIO()
        with redirect_stdout(buf):
            mod.main()
        out = buf.getvalue().strip()
        return json.loads(out)["hookSpecificOutput"]["additionalContext"] if out else ""
    return run


@pytest.mark.parametrize("hook", ["synapse_user_prompt_submit", "synapse_session_start"])
def test_a_flood_comes_out_under_the_hook_cap(wired, hook):
    ctx = wired(hook)
    assert ctx, "the hook printed nothing"
    assert len(ctx) <= HOOK_CAP
    assert "from me " not in ctx, "the agent's own post was shown"
    assert "from alice " in ctx, "a message addressed to the agent was dropped"
    assert "more not shown here" in ctx and "`synapse check --channel ch" in ctx
