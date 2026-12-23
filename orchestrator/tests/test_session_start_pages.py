"""SessionStart context comes in pages that each fit Claude Code's 10,000-character
hook cap. The fragment registers the hook as `--page k/n`; every page's process builds
the same text and prints only its own page, so the pages together carry the handoff,
identity, user and the constitution inline, where a single 94 KB output reached the
agent only as a 2 KB preview."""

from __future__ import annotations

import io
import json
import os
import re
import subprocess
import sys
import textwrap
import threading
import time
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import pytest

HOOKS = Path(__file__).resolve().parents[1] / "hooks"
sys.path.insert(0, str(HOOKS))

import oscompat  # noqa: E402
import session_start as ss  # noqa: E402

HOOK_CAP = 10_000


def u16(s: str) -> int:
    """UTF-16 units counted here, never with ss.units, so a mutant of units() can't grade itself."""
    return len(s.encode("utf-16-le")) // 2


# ---------------------------------------------------------------- the parts

@pytest.mark.parametrize("argv,want", [
    (["x", "--page", "1/6"], (1, 6)),
    (["x", "--page=3/6"], (3, 6)),
    (["x"], None),
    (["x", "--page", "7/6"], None),
    (["x", "--page", "0/6"], None),
    (["x", "--page", "a/b"], None),
    (["x", "--page"], None),
])
def test_page_argument(argv, want):
    assert ss.parse_page_arg(argv) == want


def test_text_that_fits_is_split_losslessly_between_lines():
    text = "\n".join(f"line {i} " + "x" * (i % 90) for i in range(900))
    pages = ss.paginate(text, 40, size=2000)
    assert 1 < len(pages) < 40 and all(len(p) <= 2000 for p in pages)
    assert "\n".join(pages) == text


def test_a_line_longer_than_a_page_is_split_inside_it():
    text = "short\n" + "y" * 4500 + "\nend"
    pages = ss.paginate(text, 10, size=2000)
    assert all(len(p) <= 2000 for p in pages)
    assert "".join(pages).replace("\n", "") == text.replace("\n", "")


def test_text_that_does_not_fit_says_so_on_the_last_page():
    text = "\n".join("z" * 80 for _ in range(1000))
    pages = ss.paginate(text, 3, size=2000)
    assert len(pages) == 3 and all(len(p) <= 2000 for p in pages)
    assert "did not fit in 3 parts" in pages[-1]
    assert text.startswith("\n".join(pages[:2])), "the pages before the last are not the text's start"


# ---------------------------------------------------------------- the hook

@pytest.fixture
def orch(tmp_path, monkeypatch):
    """A small orchestrator: identity, user, a log, a handoff, and memories with a
    constitution large enough to need several pages."""
    (tmp_path / "IDENTITY.md").write_text("# Identity\nI am the test agent.\n" + "identity line\n" * 300)
    (tmp_path / "USER.md").write_text("# User\nThe operator.\n" + "user line\n" * 300)
    (tmp_path / "LOG.md").write_text("\n".join(f"log {i}" for i in range(100)))
    mem = tmp_path / "memory"
    mem.mkdir()
    for i in range(60):
        (mem / f"feedback_rule_{i:02d}.md").write_text(
            f"---\nname: rule {i}\ndescription: rule {i} description\ntype: feedback\ncritical: true\n"
            f"invariant: Rule {i:02d} always holds, stated in one line " + "w" * 120 + "\n---\n\nThe story behind rule "
            f"{i}.\n" + "story\n" * 40)
    (tmp_path / "transcripts").mkdir()
    (tmp_path / "transcripts" / ".handoff.md").write_text("# Handoff\nRIGHT NOW: test handoff marker\n" + "h\n" * 200)
    monkeypatch.setattr(ss, "IDENTITY_FILE", tmp_path / "IDENTITY.md")
    monkeypatch.setattr(ss, "USER_FILE", tmp_path / "USER.md")
    monkeypatch.setattr(ss, "LOG_FILE", tmp_path / "LOG.md")
    monkeypatch.setattr(ss, "MEMORY_DIR", mem)
    monkeypatch.setattr(ss, "HANDOFF_PATH", tmp_path / "transcripts" / ".handoff.md")
    monkeypatch.setattr(ss, "PAGE_SHARE_DIR", tmp_path / "share")
    kicks = []
    monkeypatch.setattr(ss, "kick_deferred_embed", lambda: kicks.append(1))

    def run(argv, source="startup"):
        monkeypatch.setattr(ss, "PAGE_BUDGET", None)
        monkeypatch.setattr(ss, "NOW_OVERRIDE", None)
        monkeypatch.setattr(sys, "argv", ["session_start.py", *argv])
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"session_id": "t", "source": source})))
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            ss.main()
        o = out.getvalue().strip()
        return json.loads(o)["hookSpecificOutput"]["additionalContext"] if o else ""
    return run, kicks


def _pages(run, n=6, source="startup"):
    return [run(["--page", f"{k}/{n}"], source) for k in range(1, n + 1)]


def test_every_page_fits_the_hook_cap(orch):
    run, _ = orch
    pages = [p for p in _pages(run) if p]
    assert len(pages) >= 2, "the fixture should need more than one page"
    assert all(len(p) <= HOOK_CAP for p in pages)
    assert all(p.startswith('<session-context part="') for p in pages)


def test_the_pages_carry_the_handoff_identity_user_and_whole_constitution(orch):
    run, _ = orch
    pages = _pages(run)
    joined = "\n".join(pages)
    assert "test handoff marker" in pages[0], "the handoff is not first"
    assert "I am the test agent." in joined and "The operator." in joined
    for i in range(60):
        assert f"Rule {i:02d} always holds" in joined, f"invariant {i} missing from the pages"


def test_no_line_is_repeated_or_lost_across_pages(orch):
    run, _ = orch
    pages = _pages(run)
    bodies = [p.split("\n", 1)[1].rsplit("\n", 1)[0] for p in pages if p]
    lines = [l for b in bodies for l in b.split("\n") if l.startswith("- **`feedback_rule_")]
    assert len(lines) == len(set(lines)) == 60


def test_the_pages_are_the_same_from_one_run_to_the_next(orch):
    run, _ = orch
    assert _pages(run) == _pages(run)


def test_a_page_past_the_end_prints_nothing(orch):
    run, _ = orch
    pages = _pages(run, n=12)
    used = sum(1 for p in pages if p)
    assert used < 12 and all(p == "" for p in pages[used:])
    assert f'part="1/{used}"' in pages[0], "the header should give the number of pages actually used"


def test_after_a_compaction_the_deferred_embed_starts_once(orch):
    run, kicks = orch
    _pages(run, source="compact")
    assert len(kicks) == 1


def test_without_a_page_argument_the_output_is_unchanged(orch):
    run, _ = orch
    single = run([])
    assert single.startswith('<session-handoff priority="CRITICAL">')
    assert "<session-context" not in single


def test_the_budget_shrinks_to_what_the_pages_hold(orch):
    """With few pages, admission defers narrative bodies instead of letting the page
    split cut the end off: the constitution stays whole and nothing overflows."""
    run, _ = orch
    pages = _pages(run, n=3)
    joined = "\n".join(pages)
    assert "did not fit in" not in joined
    for i in range(60):
        assert f"Rule {i:02d} always holds" in joined


def test_ranking_sees_a_clock_frozen_to_the_hour_in_paged_mode(orch, monkeypatch):
    """Every page runs in its own process; ranking by a clock frozen to the hour keeps
    their texts identical, so a page boundary can't repeat or drop an item."""
    run, _ = orch
    seen = []
    real = ss.weight

    def spy(fm, now, active):
        seen.append(now)
        return real(fm, now, active)
    monkeypatch.setattr(ss, "weight", spy)
    (ss.MEMORY_DIR / "project_note.md").write_text("---\nname: note\ndescription: a ranked note\ntype: project\n---\nbody\n")
    run(["--page", "1/6"])
    assert seen and all(t.minute == 0 and t.second == 0 and t.microsecond == 0 for t in seen)



# ---------------------------------------------------------------- UTF-16 units

def test_pages_are_measured_in_utf16_units():
    """Claude Code counts the cap in UTF-16 units: an emoji counts twice."""
    text = "\n".join("\U0001F600" * (i % 60) + f" {i}" for i in range(900))
    pages = ss.paginate(text, 40, size=2000)
    assert all(u16(p) <= 2000 for p in pages)
    assert "\n".join(pages) == text


def test_a_long_line_of_emoji_is_split_under_the_cap():
    text = "a\n" + "\U0001F600" * 3000 + "\nb"
    pages = ss.paginate(text, 10, size=2000)
    assert all(u16(p) <= 2000 for p in pages)
    assert "".join(pages).replace("\n", "") == text.replace("\n", "")


def test_the_left_out_notice_fits_in_utf16_units():
    text = "\n".join("\U0001F600" * 70 for _ in range(400))
    pages = ss.paginate(text, 2, size=2000)
    assert len(pages) == 2 and "did not fit in 2 parts" in pages[-1]
    assert all(u16(p) <= 2000 for p in pages)


# ---------------------------------------------------------------- one text for every page

def _rule_lines(pages):
    bodies = [p.split("\n", 1)[1].rsplit("\n", 1)[0] for p in pages if p]
    return [l for b in bodies for l in b.split("\n") if l.startswith("- **`feedback_rule_")]


def test_every_page_comes_from_one_text_when_the_store_changes_between_pages(orch):
    """The page processes don't start at the same instant: the hour can turn, or a file
    can change, between them. Pages 2-6 must still split page 1's text."""
    run, _ = orch
    first = run(["--page", "1/6"])
    (ss.MEMORY_DIR / "feedback_rule_zz_new.md").write_text(
        "---\nname: new\ndescription: new\ntype: feedback\ncritical: true\n"
        "invariant: Rule NEW arrived between two page processes " + "q" * 400 + "\n---\nbody\n")
    rest = [run(["--page", f"{k}/6"]) for k in range(2, 7)]
    pages = [first, *rest]
    assert not any("Rule NEW" in p for p in pages), "a later page was built from a different text"
    lines = _rule_lines(pages)
    assert len(lines) == len(set(lines)) == 60


def test_a_new_handoff_or_an_old_copy_is_a_new_text(orch):
    run, _ = orch
    _pages(run)
    handoff = ss.HANDOFF_PATH
    handoff.write_text("# Handoff\nRIGHT NOW: the second compaction's handoff\n")
    os.utime(handoff, ns=(time.time_ns(), time.time_ns() + 1_000_000))
    assert "the second compaction's handoff" in _pages(run)[0], "a new handoff reused the old text"
    (ss.MEMORY_DIR / "feedback_rule_zz_later.md").write_text(
        "---\nname: later\ndescription: later\ntype: feedback\ncritical: true\ninvariant: Rule LATER is here\n---\nb\n")
    for f in ss.PAGE_SHARE_DIR.glob("*.txt"):
        old = time.time() - ss.PAGE_SHARE_SECONDS - 5
        os.utime(f, (old, old))
    assert "Rule LATER is here" in "\n".join(_pages(run)), "a copy older than the share window was reused"


def test_the_page_count_is_part_of_the_key(orch):
    run, _ = orch
    _pages(run, n=6)
    joined = "\n".join(_pages(run, n=3))
    assert "did not fit in" not in joined, "three pages reused the text sized for six"


def test_without_a_session_id_nothing_is_shared(tmp_path, monkeypatch):
    monkeypatch.setattr(ss, "PAGE_SHARE_DIR", tmp_path / "share")
    calls = []
    assert ss.shared_page_text("", "startup", 6, lambda: calls.append(1) or "t") == "t"
    assert ss.shared_page_text("", "startup", 6, lambda: calls.append(1) or "t") == "t"
    assert len(calls) == 2 and not (tmp_path / "share").exists()


def test_the_saved_text_is_private(tmp_path, monkeypatch):
    monkeypatch.setattr(ss, "PAGE_SHARE_DIR", tmp_path / "share")
    monkeypatch.setattr(ss, "HANDOFF_PATH", tmp_path / "none.md")
    ss.shared_page_text("s1", "startup", 6, lambda: "secret text")
    saved = list((tmp_path / "share").glob("*.txt"))
    assert len(saved) == 1 and saved[0].read_text() == "secret text"
    if os.name != "nt":  # Windows has no mode bits; the folder inherits the user's temp ACL
        assert (saved[0].stat().st_mode & 0o777) == 0o600
        assert ((tmp_path / "share").stat().st_mode & 0o777) == 0o700


def test_a_held_lock_falls_back_to_building_here(tmp_path, monkeypatch):
    monkeypatch.setattr(ss, "PAGE_SHARE_DIR", tmp_path / "share")
    monkeypatch.setattr(ss, "HANDOFF_PATH", tmp_path / "none.md")
    monkeypatch.setattr(ss, "PAGE_SHARE_LOCK_SECONDS", 0.2)
    ss.shared_page_text("s1", "startup", 6, lambda: "first")
    lock = next((tmp_path / "share").glob("*.lock"))
    result = []
    with open(lock, "a") as held:
        oscompat.lock(held.fileno())
        t = threading.Thread(target=lambda: result.append(ss.shared_page_text("s1", "startup", 6, lambda: "built here")), daemon=True)
        t.start()
        t.join(5)
    assert result == ["built here"], "a held lock must not hang the page"


_CHILD = textwrap.dedent("""
    import os, sys, time
    from pathlib import Path
    sys.path.insert(0, sys.argv[1])
    import session_start as ss
    ss.PAGE_SHARE_DIR = Path(sys.argv[2])
    ss.HANDOFF_PATH = Path(sys.argv[3])
    def build():
        time.sleep(0.05)
        return f"text built by {os.getpid()}"
    print(ss.shared_page_text("concurrent", "startup", 6, build))
""")


def test_six_processes_started_together_get_one_text(tmp_path):
    procs = [subprocess.Popen([sys.executable, "-c", _CHILD, str(HOOKS), str(tmp_path / "share"), str(tmp_path / "none.md")],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(6)]
    outs = [p.communicate(timeout=30)[0].strip() for p in procs]
    assert all(o.startswith("text built by ") for o in outs), outs
    assert len(set(outs)) == 1, outs


@pytest.mark.parametrize("make", [
    pytest.param("group_readable", marks=pytest.mark.skipif(os.name == "nt", reason="no mode bits on Windows")),
    "symlink"])
def test_a_share_folder_others_can_reach_is_not_used(tmp_path, monkeypatch, make):
    """On a shared /tmp another user could make the folder first: then nothing is read
    from it or written to it, and the page builds its own text."""
    share = tmp_path / "share"
    if make == "group_readable":
        share.mkdir(mode=0o755)
        share.chmod(0o755)
    else:
        (tmp_path / "elsewhere").mkdir(mode=0o700)
        share.symlink_to(tmp_path / "elsewhere")
    monkeypatch.setattr(ss, "PAGE_SHARE_DIR", share)
    monkeypatch.setattr(ss, "HANDOFF_PATH", tmp_path / "none.md")
    assert ss.shared_page_text("s1", "startup", 6, lambda: "built here") == "built here"
    assert not list(share.iterdir())



# ---------------------------------------------------------------- a large handoff (round 1 S2-1)

PARA = "The agent keeps the binding rules in view while the reviewer checks the build. " * 8


def _write_handoff(text):
    ss.HANDOFF_PATH.write_text(text)
    t = time.time_ns() + 5_000_000
    os.utime(ss.HANDOFF_PATH, ns=(t, t))


def test_a_huge_handoff_keeps_its_head_and_its_tail(orch):
    run, _ = orch
    _write_handoff("# Handoff\nRIGHT NOW: HEAD-MARKER live state\n\n" + "\n\n".join([PARA] * 80)
                   + "\n\n## RECENT TAIL\n- TAIL-MARKER the last exchange")
    pages = _pages(run)
    joined = "\n".join(pages)
    assert all(u16(p) <= HOOK_CAP for p in pages)
    assert "HEAD-MARKER" in pages[0] and "TAIL-MARKER" in joined
    assert "characters of this handoff are not shown here" in joined and str(ss.HANDOFF_PATH) in joined
    assert "did not fit in" not in joined
    for i in range(60):
        assert f"Rule {i:02d} always holds" in joined


def test_identity_and_user_survive_a_70k_handoff(orch):
    run, _ = orch
    _write_handoff("# Handoff\nRIGHT NOW: big\n\n" + "\n\n".join([PARA] * 110))
    joined = "\n".join(_pages(run))
    assert "I am the test agent." in joined and "The operator." in joined
    assert "did not fit in" not in joined


def test_the_handoff_cap_counts_what_it_leaves_out():
    content = "\n".join(f"line {i:04d} " + "x" * 70 for i in range(2000))
    capped = ss.cap_handoff(content, 6000)
    assert u16(capped) <= 6000
    head, rest = capped.split("\n\n[MS4CC: about ", 1)
    said = int(rest.split(" ", 1)[0].replace(",", ""))
    tail = rest.split("]\n\n", 1)[1]
    assert content.startswith(head) and content.endswith(tail)
    assert said == u16(content) - u16(head) - u16(tail)
    assert head.endswith(f"x" * 70) and tail.startswith("line "), "the cut is between lines"


def test_a_single_block_keeps_the_whole_handoff(orch):
    run, _ = orch
    _write_handoff("# Handoff\nRIGHT NOW: big\n\n" + "\n\n".join([PARA] * 80) + "\nEND-OF-HANDOFF")
    single = run([])
    assert "END-OF-HANDOFF" in single and "not shown here" not in single


def test_the_configured_budget_still_applies_in_paged_mode(orch, monkeypatch):
    run, _ = orch
    monkeypatch.setenv("MS4CC_CONTEXT_BUDGET_CHARS", "12000")
    seen = []
    real = ss.assemble_context

    def spy(active):
        seen.append(ss.context_budget_chars())
        return real(active)
    monkeypatch.setattr(ss, "assemble_context", spy)
    run(["--page", "1/6"])
    assert seen and max(seen) <= 12000


# ---------------------------------------------------------------- the share's housekeeping (round 1 nits)

def test_old_copies_are_pruned_and_a_held_lock_is_not(tmp_path, monkeypatch):
    share = tmp_path / "share"
    monkeypatch.setattr(ss, "PAGE_SHARE_DIR", share)
    monkeypatch.setattr(ss, "HANDOFF_PATH", tmp_path / "none.md")
    ss.shared_page_text("s-stale", "startup", 6, lambda: "nobody comes back for this")
    ss.shared_page_text("s-old", "startup", 6, lambda: "old text")
    old = time.time() - 900  # a copy is reused for seconds: fifteen minutes is past keeping
    for f in share.iterdir():
        os.utime(f, (old, old))
    ss.shared_page_text("s-old", "startup", 6, lambda: "rebuilt")  # takes the old lock again
    ss.shared_page_text("s-new", "startup", 6, lambda: "new text")
    names = {f.suffix for f in share.iterdir()}
    assert not any("nobody comes back" in f.read_text() for f in share.glob("*.txt")), "a stale copy was kept"
    assert len(list(share.glob("*.txt"))) == 2, "the copy in use was pruned, or the old one kept"
    assert len(list(share.glob("*.lock"))) == 2, "a lock taken again was pruned while in use"
    assert all(time.time() - f.lstat().st_mtime < 900 for f in share.iterdir())
    assert names == {".txt", ".lock"}


@pytest.mark.skipif(os.name == "nt", reason="no O_NOFOLLOW on Windows; only the user can write in their temp folder")
def test_a_link_planted_at_the_saved_copy_is_not_followed(tmp_path, monkeypatch):
    share = tmp_path / "share"
    monkeypatch.setattr(ss, "PAGE_SHARE_DIR", share)
    monkeypatch.setattr(ss, "HANDOFF_PATH", tmp_path / "none.md")
    ss.shared_page_text("s1", "startup", 6, lambda: "first")
    saved = next(share.glob("*.txt"))
    (tmp_path / "evil.txt").write_text("PLANTED TEXT")
    saved.unlink()
    saved.symlink_to(tmp_path / "evil.txt")
    assert ss.shared_page_text("s1", "startup", 6, lambda: "built here") == "built here"


def test_a_lock_that_never_frees_says_so_on_stderr(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(ss, "PAGE_SHARE_DIR", tmp_path / "share")
    monkeypatch.setattr(ss, "HANDOFF_PATH", tmp_path / "none.md")
    monkeypatch.setattr(ss, "PAGE_SHARE_LOCK_SECONDS", 0.1)
    ss.shared_page_text("s1", "startup", 6, lambda: "first")
    lock = next((tmp_path / "share").glob("*.lock"))
    with open(lock, "a") as held:
        oscompat.lock(held.fileno())
        assert ss.shared_page_text("s1", "startup", 6, lambda: "own") == "own"
    assert "no lock after" in capsys.readouterr().err



# ---------------------------------------------------------------- --check in paged mode (round 1 S2-2)

def _check(monkeypatch, *flags):
    monkeypatch.setattr(ss, "PAGE_BUDGET", None)
    monkeypatch.setattr(sys, "argv", ["session_start.py", "--check", *flags])
    out = io.StringIO()
    with redirect_stdout(out), redirect_stderr(io.StringIO()):
        rc = ss.check_mode()
    return rc, out.getvalue()


def test_check_passes_a_healthy_paged_store_and_reports_its_pages(orch, monkeypatch):
    rc, out = _check(monkeypatch)
    assert rc == 0, out
    assert "pages " in out and f"of {ss.SESSION_PAGES}," in out


def test_check_fails_when_the_text_needs_more_pages_than_registered(orch, monkeypatch):
    """Admission can admit every rule while the pages still overflow (a huge identity):
    only the page count shows that the split would cut the end off."""
    ss.IDENTITY_FILE.write_text("# Identity\nI am the test agent.\n" + "\n".join([PARA] * 120))
    rc, out = _check(monkeypatch)
    assert rc == 1 and f"pages and only {ss.SESSION_PAGES} are registered" in out, out
    assert "binding rule(s) did not reach context" in out, "every failure is reported, not only the first"


def test_paged_check_does_not_fail_on_headroom_alone(orch, monkeypatch):
    """Paged, the fit may lower the budget below the required items while the pages still
    hold everything: what fails is a lost rule, a lost index or too many pages."""
    real = ss.assemble_context

    def assemble(active):
        out = real(active)
        ss.LAST_ASSEMBLY["over_budget"] = True
        return out
    monkeypatch.setattr(ss, "assemble_context", assemble)
    rc, out = _check(monkeypatch)
    assert rc == 0, out
    rc, out = _check(monkeypatch, "--unpaged")
    assert rc == 1 and "required items alone exceed the budget" in out



# ---------------------------------------------------------------- round 2

def test_the_recent_tail_marker_is_pre_compacts():
    """session_start keeps its own copy so a broken import can never empty a session;
    this pins the copy to the writer's, so a rename can't turn the tail rule off silently."""
    import pre_compact
    assert ss.RECENT_TAIL_MARKER == pre_compact.RECENT_TAIL_MARKER


def test_check_fails_when_the_index_cannot_hold_every_name(orch, monkeypatch):
    real = ss.assemble_context

    def assemble(active):
        out = real(active)
        ss.LAST_ASSEMBLY["index_unlisted"] = 5
        return out
    monkeypatch.setattr(ss, "assemble_context", assemble)
    rc, out = _check(monkeypatch)
    assert rc == 1 and "could not hold even the names of 5 memories" in out, out


def test_check_prints_the_real_page_count(orch, monkeypatch):
    ss.IDENTITY_FILE.write_text("# Identity\nI am the test agent.\n" + "\n".join([PARA] * 120))
    rc, out = _check(monkeypatch)
    m = re.search(rf"pages +(\d+) of {ss.SESSION_PAGES},", out)
    assert rc == 1 and m and int(m.group(1)) > ss.SESSION_PAGES, out
