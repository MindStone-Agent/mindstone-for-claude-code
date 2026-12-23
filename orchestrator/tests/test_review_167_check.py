"""--check measures at the budget a live paged session gets (#167)."""
import io
import sys
from contextlib import redirect_stdout
from pathlib import Path

HOOKS = Path(__file__).resolve().parents[1] / "hooks"
sys.path.insert(0, str(HOOKS))
import session_start as ss  # noqa: E402

PARA = ("The agent reads the handoff before acting and keeps every binding rule in view while "
        "the reviewer checks the build against the ticket. ") * 6


def test_check_fails_when_a_paged_session_would_miss_rules(tmp_path, monkeypatch):
    (tmp_path / "IDENTITY.md").write_text("# Identity\n\n" + "\n\n".join([PARA] * 22))
    (tmp_path / "USER.md").write_text("# User\n\n" + "\n\n".join([PARA] * 15))
    mem = tmp_path / "memory"
    mem.mkdir()
    for i in range(44):
        (mem / f"feedback_rule_{i:02d}.md").write_text(
            f"---\nname: r{i}\ndescription: d{i}\ntype: feedback\ncritical: true\ninvariant: >\n"
            f"  RULE{i:02d} {PARA[:300]}\n---\n\nbody\n")
    (tmp_path / "transcripts").mkdir()
    (tmp_path / "transcripts" / ".handoff.md").write_text("# Handoff\n\n" + "\n\n".join([PARA] * 40))
    for name, rel in (("IDENTITY_FILE", "IDENTITY.md"), ("USER_FILE", "USER.md"), ("LOG_FILE", "LOG.md")):
        monkeypatch.setattr(ss, name, tmp_path / rel)
    monkeypatch.setattr(ss, "MEMORY_DIR", mem)
    monkeypatch.setattr(ss, "HANDOFF_PATH", tmp_path / "transcripts" / ".handoff.md")
    monkeypatch.setattr(ss, "PAGE_BUDGET", None)
    monkeypatch.setattr(sys, "argv", ["session_start.py", "--check"])
    out = io.StringIO()
    with redirect_stdout(out):
        rc = ss.check_mode()
    assert rc == 1, out.getvalue()
    monkeypatch.setattr(ss, "PAGE_BUDGET", None)
    monkeypatch.setattr(sys, "argv", ["session_start.py", "--check", "--unpaged"])
    with redirect_stdout(io.StringIO()):
        assert ss.check_mode() == 0, "the unpaged 80,000-char measurement should still pass this store"
