"""Synapse digests fit in a hook's context: Claude Code caps additionalContext at
10,000 characters and shows a 2 KB preview of anything longer, so a digest leaves
out the agent's own posts, cuts long bodies, drops other traffic before messages
addressed to the agent, and counts everything it leaves out."""

from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

HOOKS = Path(__file__).resolve().parents[1] / "hooks"
sys.path.insert(0, str(HOOKS))

import synapse_digest as sd  # noqa: E402

NOW = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)


class Msg:
    def __init__(self, sender, body, minutes_ago=1, mentions=()):
        self.sender_handle, self.body = sender, body
        self.created_at = (NOW - timedelta(minutes=minutes_ago)).isoformat()
        self.mentioned_handles = tuple(mentions)


def render(channels, **kw):
    return sd.render("Synapse — test", channels, "me", now=NOW, **kw)


def test_a_small_digest_keeps_its_layout():
    out = render([("ops", [Msg("alice", "@me ship it", mentions=["me"])])])
    assert out.startswith("<synapse-digest>\n# Synapse — test\n\n## #ops\n- [")
    assert "**alice**: @me ship it" in out and out.endswith("</synapse-digest>")
    assert "Not shown" not in out


def test_the_agents_own_posts_are_left_out():
    out = render([("ops", [Msg("me", "my own post"), Msg("bob", "theirs")])])
    assert "my own post" not in out and "theirs" in out
    assert render([("ops", [Msg("ME", "mine, any case")])]) is None


def test_nothing_to_show_is_none():
    assert render([("ops", [])]) is None


def test_a_long_body_is_cut_with_a_pointer_to_the_rest():
    out = render([("ops", [Msg("bob", "x" * 5000)])])
    assert "x" * sd.OTHER_BODY_CHARS in out and "x" * (sd.OTHER_BODY_CHARS + 1) not in out
    assert f"[{5000 - sd.OTHER_BODY_CHARS:,} more characters: `synapse check --channel ops`]" in out


def test_a_message_for_the_agent_keeps_a_longer_body():
    out = render([("ops", [Msg("bob", "y" * 5000, mentions=["me"])])])
    assert "y" * sd.FOR_ME_BODY_CHARS in out and "y" * (sd.FOR_ME_BODY_CHARS + 1) not in out


def test_a_broadcast_counts_as_addressed():
    assert sd.addressed_to(Msg("bob", "hi", mentions=["family"]), "me")
    assert not sd.addressed_to(Msg("bob", "hi", mentions=["someone"]), "me")


def test_a_flood_stays_under_the_cap_and_keeps_the_messages_for_the_agent():
    import re
    chatter = [Msg("bob", f"chatter {i} " + "z" * 2000, minutes_ago=100 - i) for i in range(60)]
    for_me = [Msg("alice", f"for me {i} " + "w" * 2000, minutes_ago=50 - i, mentions=["me"]) for i in range(4)]
    out = render([("ops", chatter), ("dev", for_me)])
    assert len(out) <= sd.DIGEST_MAX_CHARS
    assert all(f"for me {i} " in out for i in range(4)), "a message for the agent was dropped before the chatter"
    shown = len(re.findall(r"chatter \d+ ", out))
    note = re.search(r"#ops: (\d+) more not shown here.*?`synapse check --channel ops --limit (\d+)`", out)
    assert note and int(note.group(1)) == 60 - shown and int(note.group(2)) == 60 - shown + 5
    assert shown < 60


def test_other_traffic_goes_oldest_first():
    msgs = [Msg("bob", f"m{i} " + "q" * 380, minutes_ago=100 - i) for i in range(40)]
    out = render([("ops", msgs)], max_chars=3000)
    assert len(out) <= 3000
    assert "m39 " in out and "m0 " not in out


def test_when_only_messages_for_the_agent_remain_they_are_cut_shorter_then_dropped():
    import re
    msgs = [Msg("alice", f"f{i} " + "w" * 1400, minutes_ago=60 - i, mentions=["me"]) for i in range(20)]
    out = render([("ops", msgs)])
    assert len(out) <= sd.DIGEST_MAX_CHARS
    assert "w" * (sd.FOR_ME_SHORT_BODY_CHARS + 1) not in out, "bodies were not cut shorter first"
    kept = [int(n) for n in re.findall(r"\*\*alice\*\*: f(\d+) ", out)]
    assert kept and kept == list(range(20 - len(kept), 20)), "the oldest were not the ones dropped"
    assert f"#ops: {20 - len(kept)} more not shown" in out


def test_messages_for_the_agent_that_fit_once_cut_shorter_are_all_kept():
    msgs = [Msg("alice", f"f{i} " + "w" * 1400, minutes_ago=30 - i, mentions=["me"]) for i in range(10)]
    out = render([("ops", msgs)])
    assert len(out) <= sd.DIGEST_MAX_CHARS
    assert all(f"f{i} " in out for i in range(10)) and "more not shown" not in out


def test_old_mentions_are_counted_not_shown_when_there_is_an_age_limit():
    msgs = [Msg("bob", "old one", minutes_ago=3 * 24 * 60, mentions=["me"]),
            Msg("bob", "new one", minutes_ago=5, mentions=["me"])]
    out = render([("ops", msgs)], max_age_seconds=24 * 3600)
    assert "new one" in out and "old one" not in out
    assert "#ops: 1 mention(s) older than 24 h left out." in out
    assert "old one" in render([("ops", msgs)]), "no age limit means no age filter"


def test_only_old_mentions_still_say_so():
    out = render([("ops", [Msg("bob", "ancient", minutes_ago=10 * 24 * 60)])], max_age_seconds=24 * 3600)
    assert out is not None and "ancient" not in out and "older than 24 h" in out


def test_the_header_is_the_callers():
    out = render([("ops", [Msg("bob", "a"), Msg("carol", "b")])], header=lambda slug, n: f"## #{slug} — {n} mention(s)")
    assert "## #ops — 2 mention(s)" in out
