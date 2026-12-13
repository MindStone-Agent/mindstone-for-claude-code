"""Reviewer tests for #169: no narrative body while a name is unlisted, even a short one."""
from __future__ import annotations

import io
import sys
from contextlib import redirect_stderr
from pathlib import Path

HOOKS = Path(__file__).resolve().parents[1] / "hooks"
sys.path.insert(0, str(HOOKS))
import session_start as ss  # noqa: E402


def test_a_short_narrative_never_slips_in_while_names_are_hidden(tmp_path, monkeypatch):
    (tmp_path / "IDENTITY.md").write_text("# Identity\nI am the test agent.\n")
    (tmp_path / "USER.md").write_text("# User\nThe operator.\n")
    (tmp_path / "LOG.md").write_text("x\n")
    mem = tmp_path / "memory"
    mem.mkdir()
    for i in range(30):   # binding rules whose narrative is one word
        (mem / f"c{i:02d}.md").write_text(
            f"---\nname: c{i}\ndescription: d\ntype: feedback\ncritical: true\ninvariant: RULE{i:02d} holds.\n---\n\nok\n")
    for i in range(900):
        (mem / f"project_note_about_a_long_running_topic_{i:04d}.md").write_text(
            f"---\nname: n{i}\ndescription: NOTE{i:04d} a note\ntype: project\n---\n\nbody\n")
    for name, rel in (("IDENTITY_FILE", "IDENTITY.md"), ("USER_FILE", "USER.md"), ("LOG_FILE", "LOG.md")):
        monkeypatch.setattr(ss, name, tmp_path / rel)
    monkeypatch.setattr(ss, "MEMORY_DIR", mem)
    hidden = 0
    for budget in range(8_000, 30_001, 97):
        monkeypatch.setattr(ss, "PAGE_BUDGET", budget)
        with redirect_stderr(io.StringIO()):
            ss.assemble_context(set())
        r = ss.LAST_ASSEMBLY
        if r["index_unlisted"]:
            hidden += 1
            assert r["bodies_admitted"] == 0, (budget, r["index_unlisted"], r["bodies_admitted"])
            assert r["invariants_admitted"] == r["invariants_total"], budget
    assert hidden > 50   # control: the store really is too large for its roster
