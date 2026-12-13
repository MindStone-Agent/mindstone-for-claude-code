"""#168: every memory's name is listed before any narrative body is admitted. The index
share (40%) caps the descriptions, never the roster; only a store whose names alone don't
fit in what is left after identity, the user and the constitution lists fewer, with the
honest count, and then no narrative body is admitted either."""

from __future__ import annotations

import io
import sys
from contextlib import redirect_stderr
from pathlib import Path

import pytest

HOOKS = Path(__file__).resolve().parents[1] / "hooks"
sys.path.insert(0, str(HOOKS))

import memory_index as mi  # noqa: E402
import session_start as ss  # noqa: E402

PARA = "The agent keeps the binding rules in view while the reviewer checks the build. " * 6


@pytest.fixture
def store(tmp_path, monkeypatch):
    def make(n_notes: int, n_rules: int = 20):
        (tmp_path / "IDENTITY.md").write_text("# Identity\nI am the test agent.\n")
        (tmp_path / "USER.md").write_text("# User\nThe operator.\n")
        (tmp_path / "LOG.md").write_text("log line\n")
        mem = tmp_path / "memory"
        mem.mkdir(exist_ok=True)
        for i in range(n_rules):
            (mem / f"feedback_binding_rule_number_{i:03d}.md").write_text(
                f"---\nname: rule {i}\ndescription: rule {i} does a thing worth describing at length\n"
                f"type: feedback\ncritical: true\ninvariant: RULE{i:03d} always holds.\n---\n\n"
                + "\n\n".join([PARA] * 3))
        for i in range(n_notes):
            (mem / f"project_note_about_a_long_running_topic_{i:04d}.md").write_text(
                f"---\nname: note {i}\ndescription: NOTE{i:04d} a project note with a description\n"
                f"type: project\n---\n\n{PARA}\n")
        for name, rel in (("IDENTITY_FILE", "IDENTITY.md"), ("USER_FILE", "USER.md"), ("LOG_FILE", "LOG.md")):
            monkeypatch.setattr(ss, name, tmp_path / rel)
        monkeypatch.setattr(ss, "MEMORY_DIR", mem)

    def assemble(budget: int) -> dict:
        monkeypatch.setattr(ss, "PAGE_BUDGET", budget)
        with redirect_stderr(io.StringIO()):
            ss.assemble_context(set())
        return dict(ss.LAST_ASSEMBLY)
    return make, assemble


def test_the_floor_is_what_build_index_needs_to_list_every_name(store):
    make, _ = store
    make(300)
    memories = ss.load_memory_files()
    floor = mi.roster_floor(memories)
    _text, stats = mi.build_index(memories, floor)
    assert stats["unlisted"] == 0 and stats["listed"] == stats["entries"]
    _text, stats = mi.build_index(memories, floor - 300)
    assert stats["unlisted"] > 0, "the floor is not tight: less than it still lists every name"


def test_a_paged_budget_lists_every_name_when_they_fit_after_the_required(store):
    """400 memories with long names: their roster is more than 40% of a paged budget, but
    fits in what is left after identity, the user and the constitution."""
    make, assemble = store
    make(400)
    r = assemble(40_000)
    assert r["index_unlisted"] == 0, r["index_unlisted"]
    assert r["index_listed"] == r["index_entries"]


@pytest.mark.parametrize("n_notes", [300, 500, 800])
def test_no_narrative_body_is_admitted_while_any_name_is_unlisted(store, n_notes):
    make, assemble = store
    make(n_notes)
    for budget in range(8_000, 64_001, 4_000):
        r = assemble(budget)
        if r["index_unlisted"]:
            assert r["bodies_admitted"] == 0, (budget, r["index_unlisted"], r["bodies_admitted"])


def test_a_store_too_large_for_its_roster_still_counts_what_is_unlisted(store):
    make, assemble = store
    make(800)
    r = assemble(20_000)
    assert r["index_unlisted"] > 0 and r["index_listed"] + r["index_unlisted"] == r["index_entries"]
    assert r["bodies_admitted"] == 0


def test_a_roomy_budget_keeps_the_share_for_descriptions(store):
    """When the share already holds the roster, nothing changes: descriptions fill the share."""
    make, assemble = store
    make(60)
    r = assemble(80_000)
    assert r["index_unlisted"] == 0 and r["index_full"] > 0


def test_a_memory_index_without_the_floor_keeps_the_old_sizing(store, monkeypatch):
    """A partial deploy (an older memory_index) must not take assembly down to the minimal
    context: the allocation falls back to the share."""
    make, assemble = store
    make(60)
    monkeypatch.delattr(mi, "roster_floor")
    r = assemble(80_000)
    assert r["index_entries"] > 0 and r["index_unlisted"] == 0
    assert r["invariants_admitted"] == r["invariants_total"]
