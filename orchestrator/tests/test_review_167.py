"""Reviewer tests for PR #167: block-scalar invariants, unwrapped paragraphs, and
UTF-16 measured without session_start's own helper."""

from __future__ import annotations

import io
import json
import os
import re
import sys
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import pytest

HOOKS = Path(__file__).resolve().parents[1] / "hooks"
sys.path.insert(0, str(HOOKS))

import session_start as ss  # noqa: E402


def u16(s: str) -> int:
    """Independent oracle: never ss.units, so a mutant of units() can't grade itself."""
    return len(s.encode("utf-16-le")) // 2


PARA = ("The agent reads the handoff before acting and keeps every binding rule in view while "
        "the reviewer checks the build against the ticket. ") * 6   # ~800 chars, one line


@pytest.fixture
def store(tmp_path, monkeypatch):
    def make(handoff_chars: int, n_rules: int = 44):
        (tmp_path / "IDENTITY.md").write_text("# Identity\nI am the test agent.\n\n" + "\n\n".join([PARA] * 11))
        (tmp_path / "USER.md").write_text("# User\nThe operator.\n\n" + "\n\n".join([PARA] * 7))
        (tmp_path / "LOG.md").write_text("\n".join(f"log {i} {PARA}" for i in range(60)))
        mem = tmp_path / "memory"
        mem.mkdir(exist_ok=True)
        for i in range(n_rules):
            (mem / f"feedback_rule_{i:02d}.md").write_text(
                "---\n"
                f"name: rule {i}\n"
                f"description: rule {i} description\n"
                "type: feedback\n"
                "critical: true\n"
                "invariant: >\n"
                f"  RULE{i:02d} always holds, a binding rule written across\n"
                "  two folded lines the way real stores write them.\n"
                "---\n\n" + "\n\n".join([PARA] * 3))
        for i in range(200):
            (mem / f"project_note_{i:03d}.md").write_text(
                f"---\nname: note {i}\ndescription: NOTE{i:03d} a project note\ntype: project\n---\n\n{PARA}\n")
        (tmp_path / "transcripts").mkdir(exist_ok=True)
        (tmp_path / "transcripts" / ".handoff.md").write_text(
            "# Handoff\nRIGHT NOW: marker\n\n" + "\n\n".join([PARA] * max(1, handoff_chars // len(PARA))))
        for name, path in (("IDENTITY_FILE", "IDENTITY.md"), ("USER_FILE", "USER.md"), ("LOG_FILE", "LOG.md")):
            monkeypatch.setattr(ss, name, tmp_path / path)
        monkeypatch.setattr(ss, "MEMORY_DIR", mem)
        monkeypatch.setattr(ss, "HANDOFF_PATH", tmp_path / "transcripts" / ".handoff.md")
        monkeypatch.setattr(ss, "PAGE_SHARE_DIR", tmp_path / "share")
        monkeypatch.setattr(ss, "kick_deferred_embed", lambda: None)

    def run(argv, session="s-1", source="startup"):
        monkeypatch.setattr(ss, "PAGE_BUDGET", None)
        monkeypatch.setattr(ss, "NOW_OVERRIDE", None)
        monkeypatch.setattr(sys, "argv", ["session_start.py", *argv])
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(
            {"session_id": session, "source": source, "hook_event_name": "SessionStart",
             "cwd": str(tmp_path), "transcript_path": str(tmp_path / "t.jsonl")})))
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            ss.main()
        o = out.getvalue().strip()
        return json.loads(o)["hookSpecificOutput"]["additionalContext"] if o else ""

    def pages(n=6, **kw):
        return [run(["--page", f"{k}/{n}"], **kw) for k in range(1, n + 1)]
    return make, run, pages


@pytest.mark.parametrize("handoff_chars", [6_000, 20_000, 28_000])
def test_the_split_never_cuts_what_admission_admitted(store, handoff_chars):
    """Admission, not the page split, decides what is deferred: no left-out notice from
    the split, and the in-band count of missing rules matches the rules actually absent."""
    make, _run, pages = store
    make(handoff_chars)
    ps = pages()
    joined = "\n".join(ps)
    assert all(u16(p) <= 10_000 for p in ps)
    assert "did not fit in 6 parts" not in joined, "the page split cut text admission had admitted"
    present = set(re.findall(r"RULE(\d\d) always holds", joined))
    m = re.search(r"INCOMPLETE CONSTITUTION . (\d+) binding rule", joined)
    said_missing = int(m.group(1)) if m else 0
    assert 44 - len(present) == said_missing, (len(present), said_missing)


def test_the_left_out_notice_counts_what_was_left_out():
    text = "\n".join("z" * 80 for _ in range(1000))          # 80,999 units
    ps = ss.paginate(text, 3, size=2000)
    kept = "\n".join(ps)[: "\n".join(ps).index("\n[MS4CC:")]
    m = re.search(r"about ([\d,]+) characters of session context did not fit", ps[-1])
    assert m
    said = int(m.group(1).replace(",", ""))
    assert abs(said - (u16(text) - u16(kept))) <= 2, (said, u16(text) - u16(kept))


def test_pages_fit_in_utf16_units_by_an_independent_count():
    text = "\n".join("\U0001F600" * (i % 60) + f" {i}" for i in range(900))
    ps = ss.paginate(text, 40, size=2000)
    assert all(u16(p) <= 2000 for p in ps)
    assert "\n".join(ps) == text


def test_a_second_session_never_reads_the_firsts_text(store, monkeypatch):
    make, _run, pages = store
    make(6_000)
    first = pages(session="session-A")
    (ss.MEMORY_DIR / "feedback_rule_zz.md").write_text(
        "---\nname: zz\ndescription: zz\ntype: feedback\ncritical: true\ninvariant: >\n"
        "  RULEZZ added between two sessions.\n---\n\nbody\n")
    second = pages(session="session-B")
    assert "RULEZZ" not in "\n".join(first)
    assert "RULEZZ" in "\n".join(second), "session B reused session A's saved text"


def test_a_clear_never_reuses_the_startup_text(store):
    """/clear leaves the handoff out; a startup moments earlier in the same session put it in."""
    make, _run, pages = store
    make(6_000)
    assert "RIGHT NOW: marker" in "\n".join(pages(source="startup"))
    assert "RIGHT NOW: marker" not in "\n".join(pages(source="clear"))


@pytest.mark.skipif(os.name == "nt", reason="no uids on Windows")
def test_a_share_folder_owned_by_another_uid_is_not_used(tmp_path, monkeypatch):
    share = tmp_path / "share"
    share.mkdir(mode=0o700)
    share.chmod(0o700)
    monkeypatch.setattr(ss, "PAGE_SHARE_DIR", share)
    monkeypatch.setattr(ss, "HANDOFF_PATH", tmp_path / "none.md")
    real = os.getuid()
    monkeypatch.setattr(ss.os, "getuid", lambda: real + 1)
    assert ss.shared_page_text("s1", "startup", 6, lambda: "built here") == "built here"
    assert not list(share.iterdir())
