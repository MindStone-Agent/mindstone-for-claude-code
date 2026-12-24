"""Claude Code loads only the start of its auto-memory index (the first 200 lines or 25KB of
<config dir>/projects/<project>/memory/MEMORY.md) and cuts off the rest. SessionStart puts every
line past that cut into the session's context, starting a few lines early, in pages of its own
(--auto-memory-page k/n) that take no room from the context pages. An index too long for the pages
registered gets its remaining range named on the last page and fails --check. Nothing is trimmed
from the file."""

from __future__ import annotations

import errno
import importlib.util
import io
import json
import os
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


def register(config: Path, auto: int | None = None, context: int | None = None) -> None:
    """Claude Code's settings.json as bootstrap leaves it: `context` --page hooks and `auto`
    --auto-memory-page hooks (the fragment's counts unless given)."""
    auto = ss.AUTO_MEMORY_PAGES if auto is None else auto
    context = context or ss.SESSION_PAGES
    cmd = f"/o/.venv/bin/python {HOOKS}/session_start.py"
    hooks = [{"type": "command", "command": f"{cmd} --page {k}/{context}"} for k in range(1, context + 1)]
    hooks += [{"type": "command", "command": f"{cmd} --auto-memory-page {k}/{auto}"} for k in range(1, auto + 1)]
    (config / "settings.json").write_text(json.dumps({"hooks": {"SessionStart": [{"matcher": "*", "hooks": hooks}]}}))


def write_index(config: Path, project: Path, lines: list[str] | bytes) -> Path:
    path = config / "projects" / escaped(project) / "memory" / "MEMORY.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(lines if isinstance(lines, bytes) else ("\n".join(lines) + "\n").encode("utf-8"))
    return path


PART = re.compile(r'<auto-memory-overflow part="(\d+)/(\d+)">\n(.*?)\n</auto-memory-overflow>', re.DOTALL)
POINTER = re.compile(r"\[MS4CC: lines (\d+)-(\d+) of `([^`]+)` \(about ([\d,]+) characters\) are NOT in this session")


def part_bodies(text: str) -> list[list[str]]:
    """Each auto-memory part's index lines: after its heading and the blank line that ends it,
    without the closing tag or a closing pointer."""
    out = []
    for m in PART.finditer(text):
        body = m.group(3).split("\n\n", 1)[1]
        out.append([l for l in body.split("\n") if not POINTER.match(l)])
    return out


def injected_lines(text: str) -> list[str]:
    """Every index line the auto-memory parts in `text` carry, in order."""
    return [l for body in part_bodies(text) for l in body]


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


def parts_for(project: Path, n: int | None = None) -> list[str]:
    return ss.auto_memory_parts({"cwd": str(project)}, n or ss.AUTO_MEMORY_PAGES)


def block_for(project: Path, n: int | None = None) -> str:
    """All the parts as one text, "" when there are none."""
    return "\n".join(parts_for(project, n))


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
    assert len(parts_for(project)) == 1 and u16(block) <= ss.PAGE_CHARS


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


@pytest.mark.skipif(os.name == "nt", reason="the expected hash is of a POSIX path")
def test_a_long_project_path_finds_the_hashed_folder(env):
    config, _ = env
    project = Path(LONG_DEEP)
    want = config / "projects" / (re.sub(r"[^A-Za-z0-9]", "-", LONG_DEEP)[:200] + "-5bws1e") / "memory" / "MEMORY.md"
    want.parent.mkdir(parents=True)
    lines = fixed_lines(120, 249)
    want.write_text("\n".join(lines) + "\n")
    assert ss.auto_memory_index(project) == want
    assert injected_lines(block_for(project)) == lines[94:]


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
    path = config / "projects" / re.sub(r"[/\\:]", "-", str(project)) / "memory" / "MEMORY.md"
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
    assert injected_lines("\n".join(ss.auto_memory_parts({"cwd": str(other)}))) == lines[94:]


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
    monkeypatch.setenv("USERPROFILE", str(tmp_path))  # what Path.home() reads on Windows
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


FRAGMENT = HOOKS.parent / "settings.fragment.json"


def fragment_problems(text: str) -> list[str]:
    """How the fragment's page registrations differ from SESSION_PAGES context pages and
    AUTO_MEMORY_PAGES auto-memory pages, each registered once as k/n."""
    problems = []
    for flag, n in (("--page", ss.SESSION_PAGES), ("--auto-memory-page", ss.AUTO_MEMORY_PAGES)):
        pages = re.findall(rf"session_start\.py {flag} (\d+)/(\d+)\"", text)
        if sorted(int(k) for k, _ in pages) != list(range(1, n + 1)):
            problems.append(f"{flag}: registered {sorted(int(k) for k, _ in pages)}, want 1..{n}")
        if {int(m) for _, m in pages} != {n}:
            problems.append(f"{flag}: page counts {sorted({int(m) for _, m in pages})}, want {n}")
    return problems


def test_the_fragment_registers_exactly_session_pages_pages():
    text = FRAGMENT.read_text(encoding="utf-8")
    assert fragment_problems(text) == []
    assert ss.AUTO_MEMORY_PAGES == 40 and ss.SESSION_PAGES == 7


def test_control_one_fewer_auto_memory_page_registered_fails_the_fragment_test():
    text = FRAGMENT.read_text(encoding="utf-8")
    last = f"--auto-memory-page {ss.AUTO_MEMORY_PAGES}/{ss.AUTO_MEMORY_PAGES}\""
    entry = re.search(r'\n\s*\{\s*"type": "command",\s*"command": "[^"]*' + re.escape(last) + r'\s*\},', text)
    assert entry, "control: the last auto-memory entry is where this control expects it"
    assert fragment_problems(text[:entry.start()] + text[entry.end():])


# ---------------------------------------------------------------- the parts

def part_labels(text: str) -> list[tuple[int, int, int, int]]:
    """(k, n, first line, last line) of every part, from its heading."""
    out = []
    for m in PART.finditer(text):
        k, n = int(m.group(1)), int(m.group(2))
        lab = re.search(r"lines (\d+)-(\d+)", m.group(3).split("\n\n", 1)[0])
        out.append((k, n, int(lab.group(1)), int(lab.group(2))))
    return out


def test_a_long_overflow_fills_several_parts_every_line_once_in_order(env):
    config, project = env
    lines = fixed_lines(400, 249)
    write_index(config, project, lines)
    parts = parts_for(project)
    a = ss.LAST_AUTO_MEMORY
    assert 1 < len(parts) == a["needed"] == a["parts"] <= ss.AUTO_MEMORY_PAGES
    assert all(u16(p) <= ss.PAGE_CHARS for p in parts)
    assert injected_lines("\n".join(parts)) == lines[94:]
    labels = part_labels("\n".join(parts))
    assert [(k, n) for k, n, _, _ in labels] == [(k, len(parts)) for k in range(1, len(parts) + 1)]
    assert labels[0][2] == 95 and labels[-1][3] == 400
    assert all(nxt[2] == cur[3] + 1 for cur, nxt in zip(labels, labels[1:])), labels
    assert a["first_missing"] is None and "NOT in this session" not in "\n".join(parts)


def test_a_line_longer_than_a_part_is_split_inside_it_and_kept(env):
    config, project = env
    lines = fixed_lines(120, 249)
    lines[100] = "- " + "z" * 20_000
    write_index(config, project, lines)
    parts = parts_for(project)
    assert all(u16(p) <= ss.PAGE_CHARS for p in parts) and len(parts) >= 3
    got = injected_lines("\n".join(parts))
    assert "".join(got) == "".join(lines[94:]), "the long line was not carried whole"
    assert got[:6] == lines[94:100] and got[-19:] == lines[101:]


@pytest.mark.parametrize("width,most", [(207, 12), (249, 15), (305, 18)])
def test_a_588_line_index_fits_its_468_cut_lines_with_headroom(env, width, most):
    """Cairn's index is 588 lines after its frontmatter and loses 468: its first 120 fill Claude
    Code's 25,000, so about 208 bytes a line (width 207 plus the newline). Width 305 is the average
    of the lines it loses (the #182 review); with every line that wide the hook's cut falls at line
    80 and it carries 512 lines, more than the real index's. All fit in AUTO_MEMORY_PAGES with room
    to spare."""
    config, project = env
    lines = fixed_lines(588, width)
    path = write_index(config, project, lines)
    cut = claude_code_cut(path.read_bytes())
    if width == 207:
        assert cut == 121 and 588 - cut + 1 == 468, cut
    parts = parts_for(project)
    a = ss.LAST_AUTO_MEMORY
    assert injected_lines("\n".join(parts)) == lines[a["start"] - 1:]
    assert a["start"] <= cut and a["first_missing"] is None
    assert all(u16(p) <= ss.PAGE_CHARS for p in parts)
    assert a["needed"] <= most < ss.AUTO_MEMORY_PAGES, a["needed"]


def test_past_the_registered_parts_the_last_one_names_the_rest(env, capsys):
    config, project = env
    lines = fixed_lines(400, 249)
    path = write_index(config, project, lines)
    parts = parts_for(project, 3)
    a = ss.LAST_AUTO_MEMORY
    assert len(parts) == 3 < a["needed"] and all(u16(p) <= ss.PAGE_CHARS for p in parts)
    shown = injected_lines("\n".join(parts))
    assert shown == lines[94:94 + len(shown)]
    m = POINTER.search(parts[-1])
    assert m, "the last part does not name what is missing"
    first = 95 + len(shown)
    assert (int(m.group(1)), int(m.group(2)), m.group(3)) == (first, 400, str(path)) == (a["first_missing"], 400, str(path))
    assert int(m.group(4).replace(",", "")) == u16("\n".join(lines[first - 1:]))
    assert "needs" in parts[0] and "NOT in this session" in parts[0]
    err = capsys.readouterr().err
    assert f"lines {first}-400 are not in this session" in err and "entry 0" not in err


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
    register(config)  # the settings bootstrap leaves: every page registered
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


def memory_pages(run, n=None, **kw):
    n = n or ss.AUTO_MEMORY_PAGES
    return [run(["--auto-memory-page", f"{k}/{n}"], **kw) for k in range(1, n + 1)]


def mutant(tmp_path, monkeypatch, old: str, new: str):
    """session_start.py with one change, built from the real file so the control breaks loudly if
    the line it changes moves, and pointed at the same test store as ss."""
    src = (HOOKS / "session_start.py").read_text(encoding="utf-8")
    assert src.count(old) == 1, "the line this control changes moved: update the control"
    path = tmp_path / f"session_start_mutant_{abs(hash(old)) % 10**8}.py"
    path.write_text(src.replace(old, new), encoding="utf-8")
    spec = importlib.util.spec_from_file_location(path.stem, path)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    for name in ("IDENTITY_FILE", "USER_FILE", "LOG_FILE", "MEMORY_DIR", "HANDOFF_PATH", "PAGE_SHARE_DIR",
                 "AUTO_MEMORY_MANAGED_SETTINGS"):
        monkeypatch.setattr(m, name, getattr(ss, name))
    monkeypatch.setattr(m, "kick_deferred_embed", lambda: None)
    return m


def check(monkeypatch, module=ss):
    monkeypatch.setattr(module, "PAGE_BUDGET", None)
    monkeypatch.setattr(module, "NOW_OVERRIDE", None)
    monkeypatch.setattr(sys, "argv", ["session_start.py", "--check"])
    out = io.StringIO()
    with redirect_stdout(out), redirect_stderr(io.StringIO()):
        rc = module.check_mode()
    return rc, out.getvalue()


def test_the_auto_memory_pages_carry_every_cut_off_line(orch):
    run, lines = orch
    got = memory_pages(run)
    assert all(u16(p) <= ss.PAGE_CHARS for p in got)
    assert sum(1 for p in got if p) == 1 and all(p == "" for p in got[1:]), "a page with nothing printed"
    assert injected_lines("\n".join(got)) == lines[94:]


@pytest.mark.parametrize("n", [ss.SESSION_PAGES, 6])
def test_the_context_pages_carry_everything_else_and_no_index_line(orch, n):
    """With the fragment's pages, and with six (an install that hasn't re-run bootstrap)."""
    run, lines = orch
    got = pages(run, n)
    joined = "\n".join(got)
    assert all(u16(p) <= HOOK_CAP for p in got)
    assert "test handoff marker" in got[0] and "I am the test agent." in joined and "The operator." in joined
    for i in range(60):
        assert f"Rule {i:02d} always holds" in joined
    assert "did not fit in" not in joined
    assert HEADING not in joined and missing(joined, lines[94:]) == lines[94:]


def overflow_free(run, config, project, lines):
    """The context pages, and check's budget and index counts, with no index and with a 588-line
    index: the auto-memory lines must not change a character of them."""
    out = {}
    for label, index in (("none", None), ("588", fixed_lines(588, 249))):
        path = config / "projects" / escaped(project) / "memory" / "MEMORY.md"
        if index is None:
            path.unlink(missing_ok=True)
        else:
            write_index(config, project, index)
        out[label] = pages(run, ss.SESSION_PAGES, source=f"startup-{label}")
    return out


def test_the_auto_memory_lines_take_no_room_from_the_context_pages(orch, env):
    run, lines = orch
    config, project = env
    got = overflow_free(run, config, project, lines)
    assert got["none"] == got["588"]


def test_a_single_block_carries_them_too(orch):
    run, lines = orch
    single = run([])
    assert injected_lines(single) == lines[94:] and "<session-context" not in single


def test_after_a_clear_they_still_load(orch):
    run, lines = orch
    assert injected_lines("\n".join(memory_pages(run, source="clear"))) == lines[94:]
    assert "test handoff marker" not in "\n".join(pages(run, ss.SESSION_PAGES, source="clear"))


def test_the_hook_logs_no_line_of_the_index(orch, monkeypatch):
    run, lines = orch
    pages(run, ss.SESSION_PAGES)
    memory_pages(run)
    memory_pages(run, 1)
    run([])
    rc, out = check(monkeypatch)
    assert "SECRET-MARKER" not in run.stderr + out
    assert "SECRET-MARKER" in "\n".join(memory_pages(run)), "control: the marker is injected"


def test_check_reports_the_cut_and_passes(orch, monkeypatch):
    rc, report = check(monkeypatch)
    assert rc == 0, report
    assert re.search(r"auto memory +.*MEMORY\.md: Claude Code's limit falls at line 98 of 120 at the "
                     rf"earliest; lines 95-120 added in 1 of {ss.AUTO_MEMORY_PAGES} auto-memory pages, "
                     r"largest [\d,]+ UTF-16 units", report), report
    assert "pages           " in report and f"of {ss.SESSION_PAGES}," in report


def test_a_355_line_index_like_the_ms4cc_repos_passes_check(orch, env, monkeypatch):
    """The MS4CC repo's own index: 355 lines, 74,550 bytes (210 a line). Every cut-off line goes
    into the auto-memory pages, the context pages keep every rule and memory name, and --check
    passes."""
    run, _ = orch
    config, project = env
    lines = fixed_lines(355, 209)
    path = write_index(config, project, lines)
    assert path.stat().st_size == 74_550
    rc, report = check(monkeypatch)
    r = ss.LAST_ASSEMBLY
    assert rc == 0 and "FAIL" not in report, report
    assert r["index_unlisted"] == 0 and r["invariants_admitted"] == r["invariants_total"] == 60
    a = ss.LAST_AUTO_MEMORY
    got = memory_pages(run)
    assert injected_lines("\n".join(got)) == lines[a["start"] - 1:]
    assert sum(1 for p in got if p) == a["needed"] < ss.AUTO_MEMORY_PAGES
    assert all(u16(p) <= ss.PAGE_CHARS for p in got)
    assert all(u16(p) <= HOOK_CAP for p in pages(run, ss.SESSION_PAGES))


def test_past_the_cap_check_fails_and_the_last_page_names_the_rest(orch, env, monkeypatch):
    run, _ = orch
    config, project = env
    lines = fixed_lines(400, 249)
    path = write_index(config, project, lines)
    monkeypatch.setattr(ss, "AUTO_MEMORY_PAGES", 3)
    rc, report = check(monkeypatch)
    a = ss.LAST_AUTO_MEMORY
    assert rc == 1, report
    assert (f"FAIL: the auto-memory cap was hit: the cut-off lines of {path} need {a['needed']} pages and "
            f"only 3 are registered (AUTO_MEMORY_PAGES), so lines {a['first_missing']}-400") in report, report
    got = memory_pages(run, 3)
    m = POINTER.search(got[-1])
    assert m and int(m.group(1)) == a["first_missing"]
    assert injected_lines("\n".join(got)) == lines[94:a["first_missing"] - 1]


# ---------------------------------------------------------------- positive controls (mutants)

def test_control_without_the_parts_the_page_test_fails(orch, monkeypatch):
    run, lines = orch
    monkeypatch.setattr(ss, "auto_memory_parts", lambda hook_input, n=0: [])
    assert injected_lines("\n".join(memory_pages(run))) == []


def test_control_a_hook_that_never_prints_its_part_fails_the_page_test(orch, tmp_path, monkeypatch):
    run, lines = orch
    m = mutant(tmp_path, monkeypatch, "        auto_memory_main(*memory_page, hook_input)\n        return\n",
               "        return\n")
    got = [run(["--auto-memory-page", f"{k}/{ss.AUTO_MEMORY_PAGES}"], module=m)
           for k in range(1, ss.AUTO_MEMORY_PAGES + 1)]
    assert injected_lines("\n".join(got)) == []
    assert "I am the test agent." in "\n".join(pages(run, ss.SESSION_PAGES)), "the rest must work"


def test_control_overflow_drawn_from_the_context_pages_fails_the_no_room_test(orch, env, tmp_path, monkeypatch):
    """A mutant that puts the auto-memory lines back into the context pages' budget, as #181 did."""
    run, lines = orch
    config, project = env
    m = mutant(tmp_path, monkeypatch,
               "            preamble = \"\\n\\n\".join(p for p in (handoff, *legacy_auto_memory(hook_input)) if p)\n",
               "            preamble = \"\\n\\n\".join(p for p in (handoff, *auto_memory_parts(hook_input, 10 ** 6)) if p)\n")
    got = overflow_free(lambda argv, source="startup": run(argv, source, module=m), config, project, lines)
    assert got["none"] != got["588"]


def test_control_a_silenced_cap_fails_the_cap_test(orch, env, tmp_path, monkeypatch):
    run, _ = orch
    config, project = env
    write_index(config, project, fixed_lines(400, 249))
    m = mutant(tmp_path, monkeypatch, '        if a.get("first_missing") is not None:\n', "        if False:\n")
    monkeypatch.setattr(m, "AUTO_MEMORY_PAGES", 3)
    rc, report = check(monkeypatch, module=m)
    assert rc == 0 and "auto-memory cap was hit" not in report


def test_control_a_last_page_without_the_pointer_fails_the_cap_test(env, tmp_path, monkeypatch):
    config, project = env
    write_index(config, project, fixed_lines(400, 249))
    m = mutant(tmp_path, monkeypatch, "        if k == n and needed > n:\n", "        if False:\n")
    got = m.auto_memory_parts({"cwd": str(project)}, 3)
    assert not POINTER.search(got[-1])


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


# ---------------------------------------------------------------- settings from before the auto-memory pages (#182 review S1-1)

@pytest.mark.parametrize("context", [ss.SESSION_PAGES, 6])
def test_settings_without_the_auto_memory_pages_still_carry_the_lines_and_say_so(orch, env, context, monkeypatch):
    """A direct checkout updated by `git pull` without re-running bootstrap: its settings register
    no --auto-memory-page hooks. The context pages then carry the first part, as #181 did, with a
    notice, and --check fails."""
    run, lines = orch
    config, _ = env
    register(config, auto=0, context=context)
    got = pages(run, context)
    joined = "\n".join(got)
    assert all(u16(p) <= HOOK_CAP for p in got)
    assert missing(joined, lines[94:]) == []
    assert "register no --auto-memory-page hooks" in joined and "bootstrap.sh" in joined
    for i in range(60):
        assert f"Rule {i:02d} always holds" in joined
    rc, report = check(monkeypatch)
    assert rc == 1 and f"FAIL: Claude Code's settings register 0 of the {ss.AUTO_MEMORY_PAGES}" in report, report


def test_registered_auto_memory_pages_are_never_injected_twice(orch):
    run, lines = orch
    joined = "\n".join(pages(run, ss.SESSION_PAGES))
    assert HEADING not in joined and "register no --auto-memory-page" not in joined
    assert missing(joined, lines[94:]) == lines[94:]
    assert injected_lines("\n".join(memory_pages(run))) == lines[94:]


def test_fewer_pages_registered_than_the_fragment_has_fails_check(orch, env, monkeypatch):
    run, _ = orch
    config, _ = env
    register(config, auto=20)
    rc, report = check(monkeypatch)
    assert rc == 1 and f"FAIL: Claude Code's settings register 20 of the {ss.AUTO_MEMORY_PAGES}" in report, report
    assert "loads at most 20 page(s)" in report


def test_the_context_pages_read_the_settings_once_even_if_bootstrap_rewrites_them_mid_session_start(orch, env):
    """Cairn's caveat: the seven context processes start together. If bootstrap rewrites
    settings.json between them, they must still split one text: the notice and the first part once,
    every rule once, nothing lost."""
    run, lines = orch
    config, _ = env
    n = ss.SESSION_PAGES
    register(config, auto=0)
    first = run(["--page", f"1/{n}"], source="startup-reg")
    register(config)
    rest = [run(["--page", f"{k}/{n}"], source="startup-reg") for k in range(2, n + 1)]
    joined = "\n".join([first, *rest])
    assert joined.count("register no --auto-memory-page hooks") == 1
    assert missing(joined, lines[94:]) == []
    rules = [l for l in joined.split("\n") if l.startswith("- **`feedback_rule_")]
    assert len(rules) == len(set(rules)) == 60


def test_a_first_run_install_still_checks_its_auto_memory_index(orch, env, monkeypatch):
    run, _ = orch
    config, _ = env
    ss.IDENTITY_FILE.unlink()
    rc, report = check(monkeypatch)
    assert rc == 0, report
    assert "first-run install" in report
    assert re.search(rf"lines 95-120 added in 1 of {ss.AUTO_MEMORY_PAGES} auto-memory pages", report), report
    register(config, auto=0)
    rc, report = check(monkeypatch)
    assert rc == 1 and "FAIL: Claude Code's settings register 0 of the" in report, report


@pytest.mark.parametrize("needed_pages,registered,warns", [(3, 4, True), (2, 4, False), (4, 5, True)])
def test_check_warns_from_three_quarters_of_the_pages(orch, env, monkeypatch, needed_pages, registered, warns):
    run, _ = orch
    config, project = env
    monkeypatch.setattr(ss, "AUTO_MEMORY_PAGES", registered)
    lines = fixed_lines(94 + 36 * needed_pages - 30, 249)  # about 36 lines a part
    write_index(config, project, lines)
    rc, report = check(monkeypatch)
    a = ss.LAST_AUTO_MEMORY
    assert a["needed"] == needed_pages and a["first_missing"] is None, (a, report)
    assert rc == 0, report
    assert ("WARN: the auto-memory lines use" in report) == warns, report


def test_control_without_the_fallback_the_old_settings_test_fails(orch, env, tmp_path, monkeypatch):
    run, lines = orch
    config, _ = env
    register(config, auto=0)
    m = mutant(tmp_path, monkeypatch, "    first = auto_memory_parts(hook_input, 1)\n", "    first = []\n")
    joined = "\n".join(run(["--page", f"{k}/{ss.SESSION_PAGES}"], module=m) for k in range(1, ss.SESSION_PAGES + 1))
    assert missing(joined, lines[94:]) == lines[94:]


def test_control_a_fallback_that_always_injects_fails_the_twice_test(orch, tmp_path, monkeypatch):
    run, lines = orch
    m = mutant(tmp_path, monkeypatch, "    if auto_memory_pages_registered(session_project_dir(hook_input)):\n", "    if False:\n")
    joined = "\n".join(run(["--page", f"{k}/{ss.SESSION_PAGES}"], module=m) for k in range(1, ss.SESSION_PAGES + 1))
    assert HEADING in joined


def test_control_a_silent_registration_check_fails_the_old_settings_test(orch, env, tmp_path, monkeypatch):
    run, _ = orch
    config, _ = env
    register(config, auto=0)
    m = mutant(tmp_path, monkeypatch, "        if a.get(\"cut_off\") and registered < AUTO_MEMORY_PAGES:\n", "        if False:\n")
    rc, report = check(monkeypatch, module=m)
    assert rc == 0 and "FAIL: Claude Code's settings register" not in report


# ---------------------------------------------------------------- mutants that survived round 1 (#182 review S2-2)

@pytest.mark.parametrize("width", [3, 10, 40])
def test_many_short_lines_keep_every_part_under_the_page_size(env, width):
    """A part's newlines count against its room: 12,000 short lines put thousands in one part."""
    config, project = env
    lines = [f"{i % 10}".ljust(width, "k") for i in range(12_000)]
    write_index(config, project, lines)
    parts = parts_for(project, 10 ** 6)
    assert parts and all(u16(p) <= ss.PAGE_CHARS for p in parts), max(u16(p) for p in parts)
    assert injected_lines("\n".join(parts)) == lines[197:]


def test_every_part_comes_from_one_read_even_if_the_index_changes_mid_session_start(orch, env):
    run, _ = orch
    config, project = env
    lines = fixed_lines(400, 249)
    write_index(config, project, lines)
    n = ss.AUTO_MEMORY_PAGES
    first = run(["--auto-memory-page", f"1/{n}"], source="startup-snap")
    write_index(config, project, ["- [inserted](x.md) " + "i" * 200] * 30 + lines)
    rest = [run(["--auto-memory-page", f"{k}/{n}"], source="startup-snap") for k in range(2, n + 1)]
    assert injected_lines("\n".join([first, *rest])) == lines[94:]


def test_the_auto_memory_share_never_hands_out_the_context_text(orch):
    got_ctx = ss.shared_page_text("t-kind", "startup", 7, lambda: "CONTEXT")
    got_mem = ss.shared_page_text("t-kind", "startup", 7, lambda: "[]", kind="auto-memory")
    assert (got_ctx, got_mem) == ("CONTEXT", "[]")


def test_an_index_shaped_like_cairns_fits_in_well_under_three_quarters_of_the_pages(env):
    """Cairn's index as the review measured it: 603 file lines, a 15-line frontmatter, 120 lines
    that fill Claude Code's 25,000, then 468 cut lines of about 305 characters. The review counted
    16 of 40 pages at its real path; pytest's longer temporary path costs about a line a part."""
    config, project = env
    front = ["---", "name: memory index", "description: index of every memory", "type: index"] + \
            [f"note_{i}: x" for i in range(9)] + ["metadata: none", "---"]
    lines = front + fixed_lines(120, 207) + [l.replace("entry", "later") for l in fixed_lines(468, 305)]
    assert len(front) == 15 and len(lines) == 603
    write_index(config, project, lines)
    parts = parts_for(project)
    a = ss.LAST_AUTO_MEMORY
    assert injected_lines("\n".join(parts)) == lines[a["start"] - 1:]
    assert a["needed"] in (16, 17) and a["first_missing"] is None, a["needed"]
    assert a["needed"] < ss.AUTO_MEMORY_PAGES * ss.AUTO_MEMORY_WARN_SHARE
