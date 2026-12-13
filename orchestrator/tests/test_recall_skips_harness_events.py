"""Per-turn recall runs for people (Clint, a teammate's message) and not for the
harness: a background task's completion notice or a bare slash-command re-entry
gets no recall, while the watchdog and the context handoff still run."""

from __future__ import annotations

import json
import sys
import types
from pathlib import Path

import pytest

HOOKS = Path(__file__).resolve().parents[1] / "hooks"
sys.path.insert(0, str(HOOKS))

import user_prompt_submit as ups  # noqa: E402

NOTICE = ("<task-notification>\n<task-id>b4h50b4hi</task-id>\n<status>completed</status>\n"
          "<summary>Background command \"Re-arm the Synapse mention watch\" completed</summary>\n"
          "</task-notification>")


@pytest.mark.parametrize("prompt", [
    NOTICE,
    "  " + NOTICE,
    "/loop /synapse-watch",
    "/checkpoint",
    "/plugin:skill-name",
])
def test_harness_events_are_recognized(prompt):
    assert ups.is_harness_event(prompt)


@pytest.mark.parametrize("prompt", [
    "For MS4CC, you make the call. How would YOU fix you?",
    '<cross-session-message from="bridge:x" from-name="Cairn">#552 head is ready</cross-session-message>',
    "/loop 5m check the deploy",
    "why did the <task-notification> say the build failed?",
    "/ is not a command",
])
def test_people_are_not_harness_events(prompt):
    assert not ups.is_harness_event(prompt)


@pytest.fixture
def wired(monkeypatch, tmp_path):
    """main() with stdin, the watchdog, the handoff check and recall replaced by recorders."""
    calls = {"recall": 0, "watchdog": 0, "handoff": 0}
    db = tmp_path / "vectors.db"
    db.write_bytes(b"")
    monkeypatch.setattr(ups, "DB_PATH", db)

    def watchdog(hi):
        calls["watchdog"] += 1

    def handoff(hi):
        calls["handoff"] += 1
        return None

    monkeypatch.setattr(ups, "maybe_run_watchdog", watchdog)
    monkeypatch.setattr(ups, "maybe_handoff_directive", handoff)

    def fake_recall(*a, **k):
        calls["recall"] += 1
        return []

    monkeypatch.setitem(sys.modules, "recall", types.SimpleNamespace(recall=fake_recall))

    def run(prompt):
        monkeypatch.setattr(ups, "read_hook_input", lambda: {"prompt": prompt, "session_id": "t"})
        ups.main()
    return calls, run


def test_a_task_notice_gets_no_recall_but_keeps_the_watchdog_and_handoff(wired, capsys):
    calls, run = wired
    run(NOTICE)
    assert calls["recall"] == 0
    assert calls["watchdog"] == 1 and calls["handoff"] == 1
    assert capsys.readouterr().out == ""


def test_a_loop_reentry_gets_no_recall(wired):
    calls, run = wired
    run("/loop /synapse-watch")
    assert calls["recall"] == 0


def test_a_person_still_gets_recall(wired):
    calls, run = wired
    run("how does the checkpoint embed handle a lone surrogate")
    assert calls["recall"] >= 1


def test_a_teammate_message_still_gets_recall(wired):
    calls, run = wired
    run('<cross-session-message from="bridge:x" from-name="Cairn">#552 head 4439c3f1 is ready</cross-session-message>')
    assert calls["recall"] >= 1


def test_the_handoff_directive_still_fires_on_a_task_notice(wired, monkeypatch, capsys):
    calls, run = wired
    monkeypatch.setattr(ups, "maybe_handoff_directive", lambda hi: "CRITICAL: checkpoint now")
    run(NOTICE)
    out = capsys.readouterr().out
    assert "CRITICAL: checkpoint now" in json.loads(out)["hookSpecificOutput"]["additionalContext"]
