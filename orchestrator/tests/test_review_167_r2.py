"""Round-2 reviewer tests for #167: the handoff cap on the shapes this repo's writers produce
(a rich body, then PreCompact's RECENT TAIL section), and on one long pasted line."""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

import pytest

HOOKS = Path(__file__).resolve().parents[1] / "hooks"
sys.path.insert(0, str(HOOKS))
import pre_compact as pc  # noqa: E402
import session_start as ss  # noqa: E402


def u16(s: str) -> int:
    return len(s.encode("utf-16-le")) // 2


MARK = re.compile(r"\n\n\[MS4CC: about ([\d,]+) characters of this handoff are not shown here\. "
                  r"They are in `[^`]*`; read them there before acting on it\.\]\n\n")
PARA = "Working the ticket: the reviewer found the fit loop and I am checking each page. " * 8


def _write_like_the_writers(tmp_path, monkeypatch, paragraphs: int) -> str:
    """A rich handoff in the shape user_prompt_submit asks for, then PreCompact's own tail."""
    path = tmp_path / ".handoff.md"
    monkeypatch.setattr(ss, "HANDOFF_PATH", path)
    monkeypatch.setattr(pc, "HANDOFF_PATH", path)
    path.write_text("# HANDOFF\n\n## Mid-task + exact next step\nRIGHT NOW: run the suite.\n\n"
                    "## Decisions\n" + "\n\n".join([PARA] * paragraphs) + "\n")
    tp = tmp_path / "t.jsonl"
    tp.write_text("".join(json.dumps({"type": r, "message": {"role": r, "content": f"MSG{i:02d} " + "detail " * 120}}) + "\n"
                          for i, r in enumerate(["assistant", "user"] * 15)))
    assert pc._refresh_handoff_tail(tp)
    return path.read_text()


def test_a_capped_handoff_keeps_precompacts_recent_tail_whole(tmp_path, monkeypatch):
    full = _write_like_the_writers(tmp_path, monkeypatch, 40)
    assert u16(full) > ss.HANDOFF_MAX_UNITS            # control: the cap is exercised
    block = ss.handoff_block("compact", ss.HANDOFF_MAX_UNITS)
    assert u16(block) <= ss.HANDOFF_MAX_UNITS
    assert "RIGHT NOW: run the suite." in block
    shown = block[MARK.search(block).end():]
    assert pc.RECENT_TAIL_MARKER in shown and "Authoritative for anything" in shown
    assert set(re.findall(r"MSG(\d\d)", shown)) == set(re.findall(r"MSG(\d\d)", full[full.index(pc.RECENT_TAIL_MARKER):]))


def test_a_long_pasted_line_does_not_empty_the_capped_handoff(tmp_path, monkeypatch):
    monkeypatch.setattr(ss, "HANDOFF_PATH", tmp_path / ".handoff.md")
    ss.HANDOFF_PATH.write_text("# Handoff\nRIGHT NOW: marker\n" + "z\U0001F600" * 25_000 + "\nlast line", encoding="utf-8")
    block = ss.handoff_block("compact", ss.HANDOFF_MAX_UNITS)
    assert u16(block) <= ss.HANDOFF_MAX_UNITS and "RIGHT NOW: marker" in block
    assert u16(block) > ss.HANDOFF_MAX_UNITS // 2, f"only {u16(block)} of {ss.HANDOFF_MAX_UNITS} units used"
    assert not any(0xD800 <= ord(c) <= 0xDFFF for c in block)


def test_the_cap_marker_counts_exactly_what_is_hidden(tmp_path, monkeypatch):
    full = _write_like_the_writers(tmp_path, monkeypatch, 40)
    capped = ss.cap_handoff(full.strip(), 18_000)
    m = MARK.search(capped)
    head, tail = capped[: m.start()], capped[m.end():]
    content = full.strip()
    assert content.startswith(head) and content.endswith(tail)
    assert int(m.group(1).replace(",", "")) == u16(content) - u16(head) - u16(tail)


def test_the_cap_counts_astral_characters_in_utf16_units(tmp_path, monkeypatch):
    content = "\U0001F600" * 10_000          # 10,000 code points, 20,000 units
    capped = ss.cap_handoff(content, 15_000)
    assert u16(capped) <= 15_000
    m = MARK.search(capped)
    head, tail = capped[: m.start()], capped[m.end():]
    assert int(m.group(1).replace(",", "")) == u16(content) - u16(head) - u16(tail)


def test_the_fit_takes_as_many_passes_as_it_needs():
    """Text that shrinks half as fast as the budget (headings, notices and packing don't
    shrink): one pass, or passes of the margin alone, leave it over six pages."""
    def build():
        n = ss.PAGE_BUDGET // 2 + 40_000
        return "\n".join(["w" * 999] * (n // 1000))
    ss.PAGE_BUDGET = 55_500
    try:
        text = ss.fit_to_pages(build, 6)
        assert len(text.split("\n")) <= 6 * 9, "still more than six pages"
        assert ss.PAGE_BUDGET > 0
    finally:
        ss.PAGE_BUDGET = None


def _share(tmp_path, monkeypatch):
    share = tmp_path / "share"
    monkeypatch.setattr(ss, "PAGE_SHARE_DIR", share)
    monkeypatch.setattr(ss, "HANDOFF_PATH", tmp_path / "no-handoff")
    return share


@pytest.mark.skipif(os.name == "nt", reason="no O_NOFOLLOW on Windows; only the user can write in their temp folder")
def test_a_link_planted_at_the_lock_is_not_followed(tmp_path, monkeypatch, capsys):
    share = _share(tmp_path, monkeypatch)
    assert ss.shared_page_text("s", "startup", 6, lambda: "T") == "T"
    lock = next(share.glob("*.lock"))
    target = tmp_path / "someone-elses-file"
    target.write_text("theirs")
    os.utime(target, (1_000_000, 1_000_000))
    lock.unlink()
    lock.symlink_to(target)
    for p in share.glob("*.txt"):
        p.unlink()
    capsys.readouterr()
    assert ss.shared_page_text("s", "startup", 6, lambda: "T") == "T"
    assert target.read_text() == "theirs" and target.stat().st_mtime == 1_000_000
    assert "page share unavailable" in capsys.readouterr().err


def test_a_same_pid_leftover_does_not_stop_the_share(tmp_path, monkeypatch):
    share = _share(tmp_path, monkeypatch)
    ss.shared_page_text("s", "startup", 6, lambda: "first")
    saved = next(share.glob("*.txt"))
    saved.unlink()
    (share / f"{saved.stem}.{os.getpid()}.tmp").write_text("a crashed run's leftover")
    assert ss.shared_page_text("s", "startup", 6, lambda: "second") == "second"
    assert saved.exists(), "the copy the other pages read was never written"
    assert saved.read_text() == "second"


def _store(tmp_path, monkeypatch, identity_paras=11, handoff_paras=60, para=PARA, user_paras=7):
    (tmp_path / "IDENTITY.md").write_text("# Identity\nI am the test agent.\n\n" + "\n\n".join([para] * identity_paras))
    (tmp_path / "USER.md").write_text("# User\nThe operator.\n\n" + "\n\n".join([para] * user_paras))
    (tmp_path / "LOG.md").write_text("\n".join(f"log {i} {para}" for i in range(60)))
    mem = tmp_path / "memory"
    mem.mkdir(exist_ok=True)
    for i in range(44):
        (mem / f"feedback_rule_{i:02d}.md").write_text(
            f"---\nname: rule {i}\ndescription: rule {i}\ntype: feedback\ncritical: true\ninvariant: >\n"
            f"  RULE{i:02d} always holds, written across\n  two folded lines.\n---\n\n" + "\n\n".join([para] * 3))
    for i in range(200):
        (mem / f"project_note_{i:03d}.md").write_text(
            f"---\nname: note {i}\ndescription: NOTE{i:03d} a project note\ntype: project\n---\n\n{para}\n")
    (tmp_path / "transcripts").mkdir(exist_ok=True)
    (tmp_path / "transcripts" / ".handoff.md").write_text(
        "# Handoff\nRIGHT NOW: marker\n\n" + "\n\n".join([para] * handoff_paras))
    for name, rel in (("IDENTITY_FILE", "IDENTITY.md"), ("USER_FILE", "USER.md"), ("LOG_FILE", "LOG.md")):
        monkeypatch.setattr(ss, name, tmp_path / rel)
    monkeypatch.setattr(ss, "MEMORY_DIR", mem)
    monkeypatch.setattr(ss, "HANDOFF_PATH", tmp_path / "transcripts" / ".handoff.md")
    monkeypatch.setattr(ss, "PAGE_SHARE_DIR", tmp_path / "share")
    monkeypatch.setattr(ss, "kick_deferred_embed", lambda: None)


def _check(monkeypatch, *flags):
    import io
    from contextlib import redirect_stderr, redirect_stdout
    monkeypatch.setattr(ss, "PAGE_BUDGET", None)
    monkeypatch.setattr(ss, "NOW_OVERRIDE", None)
    monkeypatch.setattr(sys, "argv", ["session_start.py", "--check", *flags])
    out = io.StringIO()
    with redirect_stdout(out), redirect_stderr(io.StringIO()):
        rc = ss.check_mode()
    return rc, out.getvalue()


def _live_rules(tmp_path, monkeypatch):
    import io
    from contextlib import redirect_stderr, redirect_stdout
    joined = []
    n = ss.SESSION_PAGES  # the pages the fragment registers, which --check measures
    for k in range(1, n + 1):
        monkeypatch.setattr(ss, "PAGE_BUDGET", None)
        monkeypatch.setattr(ss, "NOW_OVERRIDE", None)
        monkeypatch.setattr(sys, "argv", ["session_start.py", "--page", f"{k}/{n}"])
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(
            {"session_id": "s-check", "source": "compact", "hook_event_name": "SessionStart", "cwd": str(tmp_path)})))
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            ss.main()
        o = out.getvalue().strip()
        if o:
            page = json.loads(o)["hookSpecificOutput"]["additionalContext"]
            assert u16(page) <= 10_000
            joined.append(page)
    text = "\n".join(joined)
    assert f"did not fit in {n} parts" not in text
    return len(set(re.findall(r"RULE(\d\d)", text)))


def test_paged_check_reports_what_a_live_compact_session_gets(tmp_path, monkeypatch):
    _store(tmp_path, monkeypatch, identity_paras=3, handoff_paras=10, para=PARA * 6, user_paras=2)
    rc, out = _check(monkeypatch)
    live = _live_rules(tmp_path, monkeypatch)
    m = re.search(r"CONSTITUTION +(\d+)/44", out)
    assert int(m.group(1)) == live, out
    assert rc == (0 if live == 44 else 1), out


def test_paged_check_lists_every_failure(tmp_path, monkeypatch):
    # Sized for six pages; each page registered past six takes about one page more of identity
    # to fill, so the store still loses rules and the index.
    extra = -(-(ss.SESSION_PAGES - 6) * ss.PAGE_CHARS // (len(PARA) + 2))
    _store(tmp_path, monkeypatch, identity_paras=48 + extra, handoff_paras=60)
    rc, out = _check(monkeypatch)
    assert rc == 1
    assert "binding rule(s) did not reach context" in out and "the memory index did not load" in out, out
