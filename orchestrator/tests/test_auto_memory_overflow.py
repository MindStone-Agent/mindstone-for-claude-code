"""Claude Code loads only the start of its auto-memory index (the first 200 lines or 25KB of
<config dir>/projects/<project>/memory/MEMORY.md) and cuts off the rest. SessionStart puts the
lines past that cut into the session's context, starting a few lines early, as many as fit in one
page, and names the file and line range of any that don't. Nothing is trimmed from the file."""

from __future__ import annotations

import errno
import importlib.util
import io
import json
import random
import re
import shutil
import subprocess
import sys
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import pytest

HOOKS = Path(__file__).resolve().parents[1] / "hooks"
sys.path.insert(0, str(HOOKS))

import session_start as ss  # noqa: E402

HOOK_CAP = 10_000
HEADING = "## AUTO-MEMORY INDEX: lines cut off by Claude Code's load limit"


def u16(s: str) -> int:
    """UTF-16 units counted here, never with ss.units, so a mutant of units() can't grade itself."""
    return len(s.encode("utf-16-le")) // 2


def escaped(path: Path) -> str:
    """Claude Code's folder name for a project path, written out here, not with ss's helper."""
    return re.sub(r"[^A-Za-z0-9]", "-", str(path))


def fixed_lines(n: int, width: int) -> list[str]:
    """n distinct lines, each exactly `width` bytes before its newline."""
    return [f"- [entry {i:04d}](note_{i:04d}.md) ".ljust(width, "x") for i in range(1, n + 1)]


def write_index(config: Path, project: Path, lines: list[str] | bytes) -> Path:
    path = config / "projects" / escaped(project) / "memory" / "MEMORY.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(lines if isinstance(lines, bytes) else ("\n".join(lines) + "\n").encode("utf-8"))
    return path


def injected_lines(block: str) -> list[str]:
    """The index lines a block carries: everything between its intro and its closing tag."""
    body = block.split(HEADING + "\n", 1)[1].split("\n", 1)[1]
    body = body.rsplit("\n</auto-memory-overflow>", 1)[0]
    return [l for l in body.split("\n") if not l.startswith("[MS4CC: lines ")]


def missing(text: str, lines: list[str]) -> list[str]:
    """Which of `lines` do not appear, whole, as a line of `text`."""
    have = set(text.split("\n"))
    return [l for l in lines if l not in have]


@pytest.fixture
def env(tmp_path, monkeypatch):
    """A Claude Code config folder and a project folder (no git) for the session."""
    config = tmp_path / "claude-config"
    project = tmp_path / "work" / "my.project_dir"
    project.mkdir(parents=True)
    project = project.resolve()
    config.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    monkeypatch.setattr(ss, "AUTO_MEMORY_MANAGED_SETTINGS", tmp_path / "no-managed-settings.json")
    return config, project


def block_for(project: Path, **kw) -> str:
    return ss.auto_memory_block({"cwd": str(project)}, **kw)


# ---------------------------------------------------------------- where the cut falls

def test_an_index_under_the_limit_adds_nothing(env):
    config, project = env
    path = write_index(config, project, fixed_lines(150, 99))  # 15,000 bytes, 150 lines
    assert ss.auto_memory_overflow(path) is None
    assert block_for(project) == ""
    assert ss.LAST_AUTO_MEMORY == {"path": path, "cut_off": False}


def test_an_index_exactly_at_both_limits_adds_nothing(env):
    config, project = env
    lines = fixed_lines(200, 121)  # 200 lines of 122 bytes with the newline: 24,400 bytes
    path = write_index(config, project, lines)
    assert path.stat().st_size == ss.AUTO_MEMORY_LIMIT_BYTES
    assert ss.auto_memory_overflow(path) is None


def test_an_index_over_the_size_limit_injects_exactly_the_lines_past_the_cut_with_the_overlap(env):
    config, project = env
    lines = fixed_lines(120, 249)  # 250 bytes a line with its newline: line 98 ends at 24,500
    path = write_index(config, project, lines)
    info = ss.auto_memory_overflow(path)
    assert (info["cut"], info["start"], info["total"]) == (98, 95, 120)
    assert info["lines"] == lines[94:], "not exactly lines 95-120"
    block = block_for(project)
    assert injected_lines(block) == lines[94:]
    assert lines[93] not in block, "line 94 is before the overlap and Claude Code loads it"
    assert HEADING in block and str(path) in block and "starts at line 95" in block
    assert u16(block) <= ss.AUTO_MEMORY_MAX_UNITS


def test_an_index_over_the_line_limit_injects_from_line_198(env):
    config, project = env
    lines = fixed_lines(260, 19)  # 5,200 bytes: only the 200-line limit applies
    path = write_index(config, project, lines)
    info = ss.auto_memory_overflow(path)
    assert (info["cut"], info["start"]) == (201, 198)
    assert injected_lines(block_for(project)) == lines[197:]


def test_crlf_line_ends_are_not_carried_into_the_context(env):
    config, project = env
    lines = fixed_lines(120, 249)
    write_index(config, project, ("\r\n".join(lines) + "\r\n").encode())
    block = block_for(project)
    assert "\r" not in block
    assert lines[-1] in injected_lines(block)


def test_a_missing_index_adds_nothing(env):
    config, project = env
    assert block_for(project) == "" and ss.LAST_AUTO_MEMORY == {}
    (config / "projects" / escaped(project) / "memory").mkdir(parents=True)  # the folder, no file
    assert block_for(project) == "" and ss.LAST_AUTO_MEMORY == {}


def test_a_non_utf8_byte_is_replaced_and_counted_as_bytes(env):
    config, project = env
    lines = [l.encode() for l in fixed_lines(120, 249)]
    lines[10] = lines[10][:-2] + b"\xff\xfe"            # in the part Claude Code loads
    lines[110] = b"- bad bytes \xc3\x28 here ".ljust(249, b"y")  # in the part it cuts off
    write_index(config, project, b"\n".join(lines) + b"\n")
    block = block_for(project)
    assert "- bad bytes �( here " in block
    assert ss.LAST_AUTO_MEMORY["cut"] == 98, "invalid bytes must not shift the byte count"


def test_an_unreadable_index_says_so_without_quoting_it(env, capsys):
    config, project = env
    path = write_index(config, project, fixed_lines(120, 249))
    path.chmod(0)
    try:
        if path.read_bytes() is not None:  # root, or a file system that ignores modes
            pytest.skip("this user can read a mode-000 file")
    except PermissionError:
        pass
    try:
        assert block_for(project) == ""
    finally:
        path.chmod(0o644)
    err = capsys.readouterr().err
    assert "PermissionError" in err and "entry 0" not in err


# ---------------------------------------------------------------- no gap, against Claude Code's cut

def claude_code_cut(data: bytes) -> int | None:
    """Claude Code's cut as measured on 2.1.350: the first whole line ending past 25,000
    characters (UTF-16 units, the newline counted), or line 201; None when all of it loads."""
    lines = data.split(b"\n")
    if lines and lines[-1] == b"":
        lines.pop()
    used = 0
    for i, line in enumerate(lines):
        used += u16(line.decode("utf-8", errors="replace")) + 1
        if i >= 200 or used > 25_000:
            return i + 1
    return None


def gap(config: Path, project: Path, seed: int) -> str | None:
    """Write a random index and say how the hook's injection fails to cover what Claude Code cuts
    off, or None when it covers all of it. A third of the seeds are plain ASCII, where bytes and
    characters agree and only the limit itself keeps the cut early; a third are mostly ASCII with
    a dash or an accent; a third are heavy with accents, CJK and emoji. Lines run from empty to
    600 characters."""
    rng = random.Random(seed)
    alphabet = ["abcdefghij -[]().0123456789",
                "abcdefghijklmnop -[]()." * 8 + "é—’",
                "abcdefghij -[]().é—≠→’中文\U0001F600"][seed % 3]
    lines = ["".join(rng.choice(alphabet) for _ in range(rng.choice([0, 20, 150, 240, 300, 600])))
             for _ in range(rng.randint(60, 320))]
    lines = [f"{i}:{l}" for i, l in enumerate(lines, 1)]
    path = write_index(config, project, lines)
    cc = claude_code_cut(path.read_bytes())
    info = ss.auto_memory_overflow(path)
    if cc is None:
        return None  # Claude Code loads it all; anything the hook adds is a harmless repeat
    if info is None:
        return f"seed {seed}: Claude Code cuts at line {cc}, the hook adds nothing"
    if info["start"] > cc:
        return f"seed {seed}: Claude Code cuts at line {cc}, the hook starts at {info['start']}"
    if info["lines"] != lines[info["start"] - 1:]:
        return f"seed {seed}: the injected lines are not the file's lines {info['start']}-{len(lines)}"
    return None


@pytest.mark.parametrize("seed", range(40))
def test_the_injection_never_starts_after_claude_codes_cut(env, seed):
    config, project = env
    assert gap(config, project, seed) is None


def test_the_random_indexes_do_cross_the_limit(env):
    """So the test above is not passing on files Claude Code loads whole."""
    config, project = env
    crossed = 0
    for seed in range(40):
        gap(config, project, seed)
        crossed += claude_code_cut((config / "projects" / escaped(project) / "memory" / "MEMORY.md").read_bytes()) is not None
    assert crossed >= 20, crossed


def test_control_a_hook_cutting_just_past_the_limit_fails_the_no_gap_test(env, monkeypatch):
    """A mutant cutting at 26,000 bytes, overlap kept: on ASCII lines that is past Claude Code's
    25,000 characters, and the no-gap test must catch it."""
    config, project = env
    monkeypatch.setattr(ss, "AUTO_MEMORY_LIMIT_BYTES", 26_000)
    assert any(gap(config, project, seed) for seed in range(40))


def test_multibyte_lines_are_cut_by_bytes_before_characters(env):
    """Accented and dashed lines are longer in UTF-8 bytes than in characters, so a byte count
    reaches the limit lines before Claude Code's character count does: the safe direction."""
    config, project = env
    lines = [("— é " * 61)[:240] for _ in range(105)] + [f"tail {i}" for i in range(7)]
    path = write_index(config, project, lines)
    data = path.read_bytes()
    cc = claude_code_cut(data)
    info = ss.auto_memory_overflow(path)
    by_chars = 1 + next(i for i in range(len(lines)) if sum(u16(l) + 1 for l in lines[:i + 1]) > 24_400)
    assert info["cut"] < by_chars, "the cut was counted in characters, not bytes"
    assert info["start"] <= cc


# ---------------------------------------------------------------- finding the index

def test_the_folder_name_replaces_every_non_alphanumeric():
    assert ss.project_dir_names(Path("/Users/alice/Projects/my-app")) == ["-Users-alice-Projects-my-app"]
    assert ss.project_dir_names(Path("/Users/alice/my.app_v2")) == ["-Users-alice-my-app-v2", "-Users-alice-my.app_v2"]


# Expected names from the rule as the review states it, run in JavaScript (node 2026-12-16):
#   s = p.replace(/[^a-zA-Z0-9]/g, '-'); if (s.length <= 200) return s;
#   let h = 0; for (...) { h = (h << 5) - h + p.charCodeAt(i); h |= 0 }
#   return s.slice(0, 200) + '-' + Math.abs(h).toString(36)
LONG_DEEP = "/srv/" + "deep/" * 40 + "project"             # 212 UTF-16 units
LONG_EMOJI = "/srv/" + "x\U0001F600y/" * 40 + "end"        # 208 UTF-16 units, 168 characters


@pytest.mark.parametrize("path,want", [
    ("/tmp/a\U0001F600b/\u00e9", "-tmp-a--b--"),            # outside the BMP: two units, "--"
    ("/" + "a" * 199, "-" + "a" * 199),                       # 200: not cut
    ("/" + "a" * 200, "-" + "a" * 199 + "-b6ymvl"),           # 201: cut to 200, hash appended
    (LONG_DEEP, re.sub(r"[^A-Za-z0-9]", "-", LONG_DEEP)[:200] + "-5bws1e"),
    (LONG_EMOJI, "".join("--" if ord(c) > 0xFFFF else (c if c.isascii() and c.isalnum() else "-")
                         for c in LONG_EMOJI)[:200] + "-pozcxg"),
])
def test_the_folder_name_is_claude_codes(path, want):
    assert ss._cc_sanitize(path) == want


def test_a_long_project_path_finds_the_hashed_folder(env):
    config, _ = env
    project = Path(LONG_DEEP)
    want = config / "projects" / (re.sub(r"[^A-Za-z0-9]", "-", LONG_DEEP)[:200] + "-5bws1e") / "memory" / "MEMORY.md"
    want.parent.mkdir(parents=True)
    lines = fixed_lines(120, 249)
    want.write_text("\n".join(lines) + "\n")
    assert ss.auto_memory_index(project) == want
    assert injected_lines(ss.auto_memory_block({"cwd": str(project)})) == lines[94:]


def test_a_lookup_error_never_reaches_stderr(env, monkeypatch, capsys):
    """A name too long for the file system makes stat raise with the path in the message: the
    lookup treats it as no file, and nothing is printed."""
    _, project = env

    def too_long(self):
        raise OSError(errno.ENAMETOOLONG, "File name too long", str(self))
    monkeypatch.setattr(Path, "is_file", too_long)
    assert block_for(project) == ""
    assert capsys.readouterr().err == ""


def test_the_slash_only_spelling_is_found_too(env):
    config, project = env
    path = config / "projects" / str(project).replace("/", "-") / "memory" / "MEMORY.md"
    path.parent.mkdir(parents=True)
    path.write_text("\n".join(fixed_lines(120, 249)) + "\n")
    assert ss.auto_memory_index(project) == path


def test_a_subfolder_of_a_repository_uses_the_repositorys_index(env):
    config, project = env
    (project / ".git").mkdir()
    sub = project / "src" / "deep"
    sub.mkdir(parents=True)
    path = write_index(config, project, fixed_lines(120, 249))
    assert ss.auto_memory_index(sub) == path


@pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
def test_a_linked_worktree_uses_its_main_checkouts_index(env, tmp_path):
    config, project = env
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "init.defaultBranch=main",
           "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null"]
    subprocess.run([*git, "init", "-q", str(project)], check=True)
    subprocess.run([*git, "-C", str(project), "commit", "-q", "--allow-empty", "-m", "x"], check=True)
    linked = tmp_path / "elsewhere" / "linked"
    subprocess.run([*git, "-C", str(project), "worktree", "add", "-q", "-b", "side", str(linked)], check=True)
    assert (linked / ".git").is_file()
    path = write_index(config, project, fixed_lines(120, 249))
    write_index(config, linked, fixed_lines(130, 249))  # what a cwd-keyed lookup would wrongly find
    assert ss.repo_root(linked / "x") == ss.repo_root(project) == project
    assert ss.auto_memory_index(linked) == path


def test_claude_project_dir_wins_over_the_hook_cwd(env, monkeypatch, tmp_path):
    config, project = env
    other = tmp_path / "other"
    other.mkdir()
    write_index(config, other, fixed_lines(130, 249))
    lines = fixed_lines(120, 249)
    write_index(config, project, lines)
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(project))
    assert injected_lines(ss.auto_memory_block({"cwd": str(other)})) == lines[94:]


def test_auto_memory_turned_off_adds_nothing(env, monkeypatch):
    config, project = env
    write_index(config, project, fixed_lines(120, 249))
    assert block_for(project)
    monkeypatch.setenv("CLAUDE_CODE_DISABLE_AUTO_MEMORY", "1")
    assert block_for(project) == ""
    monkeypatch.delenv("CLAUDE_CODE_DISABLE_AUTO_MEMORY")
    (config / "settings.json").write_text(json.dumps({"autoMemoryEnabled": False}))
    assert block_for(project) == ""
    (project / ".claude").mkdir()
    (project / ".claude" / "settings.local.json").write_text(json.dumps({"autoMemoryEnabled": True}))
    assert block_for(project), "local settings outrank the user's"


def test_an_auto_memory_directory_setting_is_followed(env, tmp_path, monkeypatch):
    config, project = env
    default_lines = fixed_lines(125, 249)  # 31 lines past the cut: they fit the block's page
    default = write_index(config, project, default_lines)  # the default folder: not what loads
    custom = tmp_path / "custom-memory"
    custom.mkdir()
    lines = fixed_lines(120, 249)
    (custom / "MEMORY.md").write_text("\n".join(lines) + "\n")
    (config / "settings.json").write_text(json.dumps({"autoMemoryDirectory": str(custom)}))
    assert ss.auto_memory_index(project) == custom / "MEMORY.md"
    assert injected_lines(block_for(project)) == lines[94:]
    monkeypatch.setenv("HOME", str(tmp_path))
    (config / "settings.json").write_text(json.dumps({"autoMemoryDirectory": "~/custom-memory"}))
    assert ss.auto_memory_index(project) == custom / "MEMORY.md"
    # Claude Code ignores a value that is not absolute or "~/...", and uses the default folder.
    for ignored in ("relative/dir", "~", "~/", "~user/x"):
        (config / "settings.json").write_text(json.dumps({"autoMemoryDirectory": ignored}))
        assert ss.auto_memory_index(project) == default, ignored
    (config / "settings.json").write_text(json.dumps({"autoMemoryDirectory": "relative/dir"}))
    assert injected_lines(block_for(project)) == default_lines[94:]


def test_a_named_project_folder_is_used_beside_a_config_dir(env, monkeypatch):
    config, project = env
    lines = fixed_lines(120, 249)
    named = config / "projects" / "shared-name" / "memory" / "MEMORY.md"
    named.parent.mkdir(parents=True)
    named.write_text("\n".join(lines) + "\n")
    monkeypatch.setenv("CLAUDE_CODE_PROJECT_DIR_NAME", "shared-name")
    assert ss.auto_memory_index(project) == named
    monkeypatch.setenv("CLAUDE_CODE_PROJECT_DIR_NAME", "../escape")
    assert ss.auto_memory_index(project) is None


def test_the_fragment_registers_exactly_session_pages_pages():
    text = (HOOKS.parent / "settings.fragment.json").read_text(encoding="utf-8")
    pages = re.findall(r"session_start\.py --page (\d+)/(\d+)", text)
    n = ss.SESSION_PAGES
    assert sorted(int(k) for k, _ in pages) == list(range(1, n + 1)), pages
    assert {int(m) for _, m in pages} == {n}, pages


# ---------------------------------------------------------------- the cap

def test_an_overflow_larger_than_its_page_shows_what_fits_and_names_the_rest(env):
    config, project = env
    lines = fixed_lines(400, 249)
    path = write_index(config, project, lines)
    block = block_for(project)
    a = ss.LAST_AUTO_MEMORY
    assert u16(block) <= ss.AUTO_MEMORY_MAX_UNITS
    shown = injected_lines(block)
    assert 0 < len(shown) == a["shown"] < a["lines"]
    assert shown == lines[94:94 + len(shown)], "not the first lines past the cut, in order"
    first_hidden = 95 + len(shown)
    m = re.search(r"\[MS4CC: lines (\d+)-(\d+) of `([^`]+)` \(about ([\d,]+) characters\) did not fit", block)
    assert m, "the rest is not named"
    assert (int(m.group(1)), int(m.group(2)), m.group(3)) == (first_hidden, 400, str(path))
    assert int(m.group(4).replace(",", "")) == u16("\n".join(lines[first_hidden - 1:]))
    assert f"from line {first_hidden}" in block


def test_a_single_line_longer_than_the_page_is_named_not_dropped(env):
    config, project = env
    lines = fixed_lines(120, 249)
    lines[100] = "- " + "z" * 12_000
    write_index(config, project, lines)
    block = block_for(project)
    assert u16(block) <= ss.AUTO_MEMORY_MAX_UNITS
    assert "[MS4CC: lines 101-120 of" in block and injected_lines(block) == lines[94:100]


# ---------------------------------------------------------------- the hook

@pytest.fixture
def orch(tmp_path, monkeypatch, env):
    """A small orchestrator, as in test_session_start_pages, plus an auto-memory index that is
    over Claude Code's limit."""
    config, project = env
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
    for name, value in (("IDENTITY_FILE", tmp_path / "IDENTITY.md"), ("USER_FILE", tmp_path / "USER.md"),
                        ("LOG_FILE", tmp_path / "LOG.md"), ("MEMORY_DIR", mem),
                        ("HANDOFF_PATH", tmp_path / "transcripts" / ".handoff.md"),
                        ("PAGE_SHARE_DIR", tmp_path / "share")):
        monkeypatch.setattr(ss, name, value)
    monkeypatch.setattr(ss, "kick_deferred_embed", lambda: None)
    lines = fixed_lines(120, 249)  # lines 95-120 (26 lines, 6,500 bytes) fit the block's page
    lines[114] = "- SECRET-MARKER-7f3a must never reach a log ".ljust(249, "x")
    write_index(config, project, lines)
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(project))  # as Claude Code sets it for hooks; --check reads it

    def run(argv, source="startup", module=ss):
        monkeypatch.setattr(module, "PAGE_BUDGET", None)
        monkeypatch.setattr(module, "NOW_OVERRIDE", None)
        monkeypatch.setattr(sys, "argv", ["session_start.py", *argv])
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(
            {"session_id": "t-auto", "source": source, "cwd": str(project)})))
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            module.main()
        o = out.getvalue().strip()
        run.stderr += err.getvalue()
        return json.loads(o)["hookSpecificOutput"]["additionalContext"] if o else ""
    run.stderr = ""
    return run, lines


def pages(run, n, **kw):
    return [run(["--page", f"{k}/{n}"], **kw) for k in range(1, n + 1)]


@pytest.mark.parametrize("n", [ss.SESSION_PAGES, 6])
def test_the_pages_carry_every_cut_off_line_and_everything_else(orch, n):
    """With the fragment's pages, and with six (an install that hasn't re-run bootstrap)."""
    run, lines = orch
    got = pages(run, n)
    joined = "\n".join(got)
    assert all(u16(p) <= HOOK_CAP for p in got)
    assert missing(joined, lines[94:]) == []
    assert "test handoff marker" in got[0] and "I am the test agent." in joined and "The operator." in joined
    assert joined.index("test handoff marker") < joined.index(HEADING) < joined.index("<orchestrator-context>")
    for i in range(60):
        assert f"Rule {i:02d} always holds" in joined
    assert "did not fit in" not in joined


def test_a_single_block_carries_them_too(orch):
    run, lines = orch
    single = run([])
    assert missing(single, lines[94:]) == [] and "<session-context" not in single


def test_after_a_clear_they_still_load(orch):
    run, lines = orch
    joined = "\n".join(pages(run, ss.SESSION_PAGES, source="clear"))
    assert missing(joined, lines[94:]) == [] and "test handoff marker" not in joined


def test_the_hook_logs_no_line_of_the_index(orch, monkeypatch):
    run, lines = orch
    pages(run, ss.SESSION_PAGES)
    run([])
    out = io.StringIO()
    monkeypatch.setattr(sys, "argv", ["session_start.py", "--check"])
    monkeypatch.setattr(ss, "PAGE_BUDGET", None)
    err = io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        ss.check_mode()
    assert "SECRET-MARKER" not in run.stderr + out.getvalue() + err.getvalue()
    assert "SECRET-MARKER" in "\n".join(pages(run, ss.SESSION_PAGES)), "control: the marker is injected"


def test_check_reports_the_cut(orch, monkeypatch):
    run, lines = orch
    out = io.StringIO()
    monkeypatch.setattr(sys, "argv", ["session_start.py", "--check"])
    with redirect_stdout(out), redirect_stderr(io.StringIO()):
        rc = ss.check_mode()
    report = out.getvalue()
    assert rc == 0, report
    assert re.search(r"auto memory +.*MEMORY\.md: Claude Code's limit falls at line 98 of 120 at the "
                     r"earliest; lines 95-120 added, 26 of 26 shown", report), report
    assert f"pages           " in report and f"of {ss.SESSION_PAGES}," in report


# ---------------------------------------------------------------- positive controls (mutants)

def test_control_without_the_injection_the_page_test_fails(orch, monkeypatch):
    """The page test above must fail when the hook adds nothing: same run, injection removed."""
    run, lines = orch
    monkeypatch.setattr(ss, "auto_memory_block", lambda hook_input, max_units=0: "")
    joined = "\n".join(pages(run, ss.SESSION_PAGES))
    assert missing(joined, lines[94:]) == lines[94:]


def test_control_a_hook_built_without_the_wiring_fails_the_page_test(orch, tmp_path, monkeypatch):
    """A source mutant: session_start.py with main() prepending only the handoff, as before this
    change. Built from the real file, so the control breaks if the wiring line moves."""
    run, lines = orch
    src = (HOOKS / "session_start.py").read_text(encoding="utf-8")
    wiring = "    preamble = \"\\n\\n\".join(p for p in (handoff, auto_memory_block(hook_input)) if p)\n"
    assert src.count(wiring) == 1, "the wiring line changed: update this control"
    mutant_path = tmp_path / "session_start_mutant.py"
    mutant_path.write_text(src.replace(wiring, "    preamble = handoff\n"), encoding="utf-8")
    spec = importlib.util.spec_from_file_location("session_start_mutant", mutant_path)
    mutant = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mutant)
    for name in ("IDENTITY_FILE", "USER_FILE", "LOG_FILE", "MEMORY_DIR", "HANDOFF_PATH", "PAGE_SHARE_DIR",
                 "AUTO_MEMORY_MANAGED_SETTINGS"):
        monkeypatch.setattr(mutant, name, getattr(ss, name))
    monkeypatch.setattr(mutant, "kick_deferred_embed", lambda: None)
    got = [run(["--page", f"{k}/{ss.SESSION_PAGES}"], module=mutant) for k in range(1, ss.SESSION_PAGES + 1)]
    joined = "\n".join(got)
    assert "I am the test agent." in joined, "the mutant must otherwise work"
    assert missing(joined, lines[94:]) == lines[94:]


def test_control_without_the_overlap_the_exact_lines_test_fails(env, monkeypatch):
    config, project = env
    lines = fixed_lines(120, 249)
    path = write_index(config, project, lines)
    monkeypatch.setattr(ss, "AUTO_MEMORY_OVERLAP_LINES", 0)
    info = ss.auto_memory_overflow(path)
    assert info["start"] == 98 and info["lines"] != lines[94:]


def test_control_a_hook_that_cuts_late_fails_the_no_gap_test(env, monkeypatch):
    """A mutant cutting at 40,000 bytes with no overlap: the no-gap test must catch it."""
    config, project = env
    monkeypatch.setattr(ss, "AUTO_MEMORY_LIMIT_BYTES", 40_000)
    monkeypatch.setattr(ss, "AUTO_MEMORY_OVERLAP_LINES", 0)
    assert any(gap(config, project, seed) for seed in range(40))
