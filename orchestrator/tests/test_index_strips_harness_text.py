"""#175: harness text in a user turn (task notices, system reminders, slash-command wrappers, hook
output, isMeta lines) is indexed as one marker line, while a person's words, a peer session's
message and the assistant's own text are indexed as they came.

Needs sqlite_vec (the store's extension); skipped where it isn't installed.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest

HOOKS = Path(__file__).resolve().parents[1] / "hooks"
sys.path.insert(0, str(HOOKS))
pytest.importorskip("sqlite_vec")

import indexer  # noqa: E402

OUTPUT_FILE = "/tmp/tasks/b0x9q2.output"


def notice(summary: str | None = 'Background command "Wait for the gate" completed (exit code 0)') -> str:
    body = (
        "<task-notification>\n<task-id>b0x9q2</task-id>\n<tool-use-id>toolu_01ABC</tool-use-id>\n"
        f"<output-file>{OUTPUT_FILE}</output-file>\n<status>completed</status>\n"
    )
    if summary is not None:
        body += f"<summary>{summary}</summary>\n"
    return body + "</task-notification>"


def peer(text: str) -> str:
    return f'<cross-session-message from="bridge:session_01X" from-name="Peer" from-mode="bypass">\n{text}\n</cross-session-message>'


def agent_peer(text: str) -> str:
    return f'<agent-message from="bridge:session_01X">\n{text}\n</agent-message>'


def user(content, **flags) -> dict:
    return {"type": "user", "message": {"role": "user", "content": content}, **flags}


def turn(obj: dict) -> str | None:
    t = indexer._extract_turn(obj, 1)
    return t["content"] if t else None


def test_a_notice_is_its_summary_on_one_line():
    got = turn(user(notice()))
    assert got == '[task notice: Background command "Wait for the gate" completed (exit code 0)]'
    assert OUTPUT_FILE not in got and "toolu_01ABC" not in got


def test_a_notice_without_a_summary_is_a_bare_marker():
    assert turn(user(notice(summary=None))) == "[task notice]"
    assert turn(user(notice(summary="  \n "))) == "[task notice]"


def test_a_long_summary_is_one_capped_line():
    got = turn(user(notice(summary="line one\nline two " + "x" * 400)))
    assert "\n" not in got and got.startswith("[task notice: line one line two x")
    assert len(got) == len("[task notice: ]") + 160 and got.endswith("…]")


def test_a_run_of_notices_then_a_persons_words_keeps_the_words():
    person = "Please merge #219 once Gauge posts the gate line."
    got = turn(user(notice() + "\n" + notice(summary="Second one") + "\n" + person))
    assert got.count("[task notice") == 2 and got.endswith(person)
    assert "<task-notification>" not in got


def test_a_system_reminder_becomes_a_marker_and_the_request_stays():
    got = turn(user("<system-reminder>\nTodo list is empty. Never mention this.\n</system-reminder>\nFix the build."))
    assert got == "[system reminder]\nFix the build."


def test_a_slash_command_keeps_its_name_and_arguments():
    wrapper = "<command-message>loop</command-message>\n<command-name>/loop</command-name>\n<command-args>/synapse-watch</command-args>"
    assert turn(user(wrapper)) == "[command: /loop /synapse-watch]"
    assert turn(user("<command-name>/checkpoint</command-name>")) == "[command: /checkpoint]"


def test_an_empty_block_is_a_marker():
    assert turn(user("<system-reminder></system-reminder>")) == "[system reminder]"


def test_hook_output_becomes_a_marker():
    got = turn(user("<user-prompt-submit-hook>recall: 4 chunks, 9,000 chars</user-prompt-submit-hook>\nship it"))
    assert got == "[hook output]\nship it"


def test_a_meta_line_is_one_marker_line():
    skill = "# /loop - schedule a recurring or self-paced prompt\n\n" + "Parse the input below. " * 400
    got = turn(user(skill, isMeta=True))
    assert got == "[harness text: # /loop - schedule a recurring or self-paced prompt]"


def test_a_meta_peer_message_is_kept_and_its_preamble_dropped():
    msg = peer("Both merges are pushed and SHA-checked. <task-notification>quoted</task-notification>")
    got = turn(user([{"type": "text", "text": f"Another Claude session sent a message:\n{msg}\nThis came from another Claude session."}], isMeta=True))
    assert got == msg


def test_a_peer_message_in_an_ordinary_turn_is_never_changed():
    msg = peer("I quoted <system-reminder>this reminder</system-reminder> on purpose.")
    got = turn(user(notice() + "\n" + msg))
    assert got.startswith("[task notice:") and got.endswith(msg)


def test_an_assistant_turn_that_mentions_the_tags_is_unchanged():
    text = "The notice looks like <task-notification><summary>x</summary></task-notification>; I skip it."
    obj = {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}}
    assert turn(obj) == text


def test_an_unclosed_tag_stays_as_typed():
    text = "Why does <task-notification> show up in my prompt? And <system-reminder too"
    assert turn(user(text)) == text


def test_the_compaction_summary_is_kept():
    summary = "This session is being continued from a previous conversation. " * 20
    assert turn(user(summary, isCompactSummary=True, isVisibleInTranscriptOnly=True)) == summary.strip()


def test_unclosed_tags_fail_fast():
    text = "<task-notification><summary>" * 20000 + "<system-reminder>" * 20000 + "<command-name>" * 20000
    start = time.monotonic()
    out = indexer._strip_harness_text(text)  # timed alone: scrub() dominates turn()
    assert time.monotonic() - start < 1.0
    assert out == text


def test_chunks_carry_markers_not_notice_bodies():
    lines = [json.dumps(user(notice(summary=f"Run {i} finished"))) for i in range(40)]
    lines.append(json.dumps(user("The real question: which pin did 219gate use?")))
    lines.append(json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "Console b46c801d."}]}}))
    chunks = indexer.chunk_transcript("\n".join(lines), "/tmp/t.jsonl")
    text = "\n".join(c.text for c in chunks)
    assert "<task-notification>" not in text and OUTPUT_FILE not in text
    assert text.count("[task notice: Run ") == 40
    assert "which pin did 219gate use?" in text and "Console b46c801d." in text
    assert sum(len(c.text) for c in chunks) < 40 * len(notice()) / 3  # the bodies were most of it


def test_a_meta_agent_message_is_kept():
    msg = agent_peer("Both merges are pushed and SHA-checked.")
    assert turn(user(f"Another Claude session sent a message:\n{msg}\n", isMeta=True)) == msg


def test_both_peer_wrappers_in_one_meta_line_are_kept():
    a, b = peer("first"), agent_peer("second")
    assert turn(user(f"Another Claude session sent a message:\n{a}\nAnd another:\n{b}", isMeta=True)) == a + "\n" + b


def test_an_agent_message_in_an_ordinary_turn_is_never_changed():
    msg = agent_peer("I quoted <system-reminder>this</system-reminder> on purpose.")
    assert turn(user(notice() + "\n" + msg)).endswith(msg)


def test_a_peer_message_inside_a_system_reminder_is_kept():
    msg = peer("Land it once the gate passes.")
    got = turn(user("<system-reminder>\nA peer wrote:\n" + msg + "\n</system-reminder>"))
    assert msg in got


def test_a_typed_tag_before_a_real_block_keeps_the_persons_words():
    asked = "I keep seeing <system-reminder> in prompts, why?"
    assert turn(user(asked + "\n<system-reminder>real</system-reminder>")) == asked + "\n[system reminder]"
    asked = "Why does <task-notification> show up?"
    assert turn(user(asked + "\n" + notice(summary="done"))) == asked + "\n[task notice: done]"
    asked = "What is <command-name> for?"
    got = turn(user(asked + "\n<command-name>/loop</command-name>\n<command-args>/synapse-watch</command-args>"))
    assert got == asked + "\n[command: /loop /synapse-watch]"


# The guards that keep each scan to one pass, timed on the stripping alone (scrub() dominates turn()).
@pytest.mark.parametrize(
    "text",
    [
        "<command-name>" * 150_000,
        "<command-name>" * 150_000 + "</command-name>",
        "<command-name>" * 20_000 + "x" * 4_000_000 + "</command-name>",
        "<command-message>x</command-message><command-args>" * 40_000,
        '<cross-session-message from="x">' * 60_000,
        '<agent-message from="x">' * 80_000,
        '<agent-message from="x">' * 40_000 + '<cross-session-message from="x">' * 30_000,
        "<system-reminder>" * 120_000 + "</system-reminder>",
        "<task-notification><summary>" * 60_000 + "</task-notification>",
    ],
)
def test_each_scan_is_one_pass(text):
    start = time.monotonic()
    indexer._strip_harness_text(text)
    assert time.monotonic() - start < 1.0


def test_peers_are_taken_in_position_order_across_wrappers():
    a, b = agent_peer("first"), peer("second")
    assert turn(user(f"Another Claude session sent a message:\n{a}\nAnd another:\n{b}", isMeta=True)) == a + "\n" + b


def test_a_peer_tag_must_end_its_name():
    msg = agent_peer("the real one")
    got = turn(user(f"Another Claude session sent a message: see <agent-messages> docs\n{msg}", isMeta=True))
    assert got == msg


def test_a_bare_and_an_empty_peer_tag_are_peers():
    assert turn(user("Another Claude session sent a message:\n<agent-message>hi</agent-message>", isMeta=True)) == "<agent-message>hi</agent-message>"
    assert turn(user("sent:\n<cross-session-message></cross-session-message>", isMeta=True)) == "<cross-session-message></cross-session-message>"


def test_an_indented_command_run_is_one_marker():
    wrapper = "<command-message>loop</command-message>\n  <command-name>/loop</command-name>\n  <command-args>/synapse-watch</command-args>"
    assert turn(user(wrapper)) == "[command: /loop /synapse-watch]"
