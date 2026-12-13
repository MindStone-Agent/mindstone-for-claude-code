"""SessionStart context comes in pages that each fit Claude Code's 10,000-character
hook cap. The fragment registers the hook as `--page k/n`; every page's process builds
the same text and prints only its own page, so the pages together carry the handoff,
identity, user and the constitution inline, where a single 94 KB output reached the
agent only as a 2 KB preview."""

from __future__ import annotations

import io
import json
import sys
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import pytest

HOOKS = Path(__file__).resolve().parents[1] / "hooks"
sys.path.insert(0, str(HOOKS))

import session_start as ss  # noqa: E402

HOOK_CAP = 10_000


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
