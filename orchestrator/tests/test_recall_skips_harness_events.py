"""Per-turn recall runs for people (the operator, a teammate's message) and not for
the harness: a background task's completion notice or a bare slash-command re-entry
gets no recall, and one log line without its text, while the watchdog and the context
handoff still run."""

from __future__ import annotations

import json
import sys
import types
from pathlib import Path

import pytest

HOOKS = Path(__file__).resolve().parents[1] / "hooks"
sys.path.insert(0, str(HOOKS))

import recall_usage  # noqa: E402
import user_prompt_submit as ups  # noqa: E402

NOTICE = ("<task-notification>\n<task-id>t0000001</task-id>\n<status>completed</status>\n"
          "<summary>Background command \"Run the test suite\" completed (exit code 0)</summary>\n"
          "</task-notification>")
PERSON = "Which memory covers the retry cap rule?"
# The shapes a teammate's message takes: as the hook receives it, and as the transcript stores it.
TEAMMATE_HOOK = ('<cross-session-message from="bridge:x" from-name="Builder">'
                 'PR head is ready for review</cross-session-message>')
TEAMMATE = ('Another Claude session sent a message: <cross-session-message from="bridge:x" '
            'from-name="Builder">PR head is ready for review</cross-session-message>')
AGENT_MSG = 'Another Claude session sent a message: <agent-message from="a1b2c3">PR is pushed</agent-message>'


@pytest.mark.parametrize("prompt,kind", [
    (NOTICE, "notice"),
    ("  " + NOTICE, "notice"),
    (NOTICE + "\n" + NOTICE, "notice"),
    (NOTICE.replace("\n", "\r\n"), "notice"),
    ("﻿" + NOTICE, "notice"),
    ("​" + NOTICE, "notice"),
    ("/loop /synapse-watch", "command"),
    ("/checkpoint", "command"),
    ("/plugin:skill-name", "command"),
])
def test_harness_events_are_recognized(prompt, kind):
    assert ups.harness_event_kind(prompt) == kind
    assert ups.is_harness_event(prompt)


@pytest.mark.parametrize("prompt", [
    PERSON,
    TEAMMATE_HOOK,
    TEAMMATE,
    AGENT_MSG,
    "/loop 5m check the deploy",
    "/review 165",
    "why did the <task-notification> say the build failed?",
    NOTICE + "\nAlso, can you check the deploy?",  # a person's words after a notice keep the prompt
    "/ is not a command",
])
def test_people_are_not_harness_events(prompt):
    assert ups.harness_event_kind(prompt) is None
    assert not ups.is_harness_event(prompt)


def test_many_notices_then_a_person_is_classified_fast():
    import time
    s = (NOTICE + "\n") * 24 + "Also, can you check the deploy?"
    t0 = time.perf_counter()
    assert ups.harness_event_kind(s) is None
    assert time.perf_counter() - t0 < 0.5, "catastrophic backtracking in _NOTICES_ONLY"


def test_many_notices_alone_are_still_a_notice():
    assert ups.harness_event_kind((NOTICE + "\n") * 40) == "notice"


@pytest.fixture
def wired(monkeypatch, tmp_path):
    """main() with stdin, the watchdog, the handoff check and recall replaced by recorders,
    and the usage log redirected to a temp file."""
    calls = {"recall": 0, "watchdog": 0, "handoff": 0}
    db = tmp_path / "vectors.db"
    db.write_bytes(b"")
    monkeypatch.setattr(ups, "DB_PATH", db)
    log = tmp_path / "recall_usage.jsonl"
    monkeypatch.setattr(recall_usage, "LOG_PATH", log)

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

    def skips():
        if not log.exists():
            return []
        return [json.loads(l) for l in log.read_text().splitlines() if '"auto-skip"' in l]
    return calls, run, skips


def test_a_task_notice_gets_no_recall_but_keeps_the_watchdog_and_handoff(wired, capsys):
    calls, run, skips = wired
    run(NOTICE)
    assert calls["recall"] == 0
    assert calls["watchdog"] == 1 and calls["handoff"] == 1
    assert capsys.readouterr().out == ""


def test_a_skip_is_logged_once_without_the_prompt(wired):
    calls, run, skips = wired
    run(NOTICE)
    run("/loop /synapse-watch")
    rows = skips()
    assert [r["kind"] for r in rows] == ["notice", "command"]
    assert all(set(r) == {"ts", "path", "kind"} for r in rows), "a skip line carries the prompt"


def test_a_loop_reentry_gets_no_recall(wired):
    calls, run, skips = wired
    run("/loop /synapse-watch")
    assert calls["recall"] == 0


@pytest.mark.parametrize("prompt", [PERSON, TEAMMATE_HOOK, TEAMMATE, AGENT_MSG,
                                    NOTICE + "\nAlso, can you check the deploy?"])
def test_people_still_get_recall_and_no_skip_line(wired, prompt):
    calls, run, skips = wired
    run(prompt)
    assert calls["recall"] >= 1
    assert skips() == []


def test_the_handoff_directive_still_fires_on_a_task_notice(wired, monkeypatch, capsys):
    calls, run, skips = wired
    monkeypatch.setattr(ups, "maybe_handoff_directive", lambda hi: "CRITICAL: checkpoint now")
    run(NOTICE)
    out = capsys.readouterr().out
    assert "CRITICAL: checkpoint now" in json.loads(out)["hookSpecificOutput"]["additionalContext"]
