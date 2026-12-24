"""Files, pipes and output are UTF-8 on every platform.

On Windows, Python's default for all three is the ANSI code page. One emoji in a memory file then
stopped SessionStart from loading anything (exit 0, no identity and no rules), and a dash written
by one hook was read back garbled by the next. The source check runs everywhere, so a call without
an encoding fails on the Mac where it is written."""
from __future__ import annotations

import ast
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ORCH = Path(__file__).resolve().parents[1]
ENGINE = [ORCH / d for d in ("hooks", "fleet", "integrations", "runbooks")] + [ORCH.parent / "synapse"]
SOURCES = sorted(p for d in ENGINE for p in d.rglob("*.py"))
ENTRY_POINTS = [p for p in SOURCES if p.parent.name in ("hooks", "runbooks", "fleet")
                and "if __name__ ==" in p.read_text(encoding="utf-8")]
TEXT = "— café “hi” 🐧"


def platform_text_calls(source: str) -> list[str]:
    """Text reads, writes and pipes that leave the encoding, or a write's newline, to the platform."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        method = isinstance(node.func, ast.Attribute)
        name = node.func.attr if method else getattr(node.func, "id", "")
        owner = getattr(node.func.value, "id", "") if method else ""
        given = {k.arg: k.value for k in node.keywords}
        if name in ("read_text", "write_text"):
            if "encoding" not in given or (name == "write_text" and "newline" not in given):
                found.append(f"{name}:{node.lineno}")
        elif name in ("open", "fdopen") and (owner, name) != ("os", "open") and owner not in ("opener", "urllib"):
            args = node.args if method and name == "open" else node.args[1:]
            mode = args[0] if args else given.get("mode")
            if "encoding" not in given and "b" not in (getattr(mode, "value", None) or "r"):
                found.append(f"{name}:{node.lineno}")
        elif "encoding" not in given and any(getattr(given.get(k), "value", None) is True for k in ("text", "universal_newlines")):
            found.append(f"{name}:{node.lineno}")
    return found


@pytest.mark.parametrize("call", ["p.read_text()", "p.write_text(x, encoding='utf-8')", "open(p)", "open(p, 'a')", "p.open()",
                                  "p.open('w')", "os.fdopen(fd, 'w')", "subprocess.run(c, text=True)"])
def test_the_source_check_can_fail(call):
    assert platform_text_calls(call)


@pytest.mark.parametrize("call", ["p.read_text(encoding='utf-8')", "open(p, 'rb')", "p.open('rb')", "os.open(p, f)",
                                  "p.write_text(x, encoding='utf-8', newline='\\n')", "subprocess.run(c, capture_output=True)"])
def test_the_source_check_can_pass(call):
    assert not platform_text_calls(call)


@pytest.mark.parametrize("path", SOURCES, ids=lambda p: p.relative_to(ORCH.parent).as_posix())
def test_no_engine_file_leaves_its_encoding_to_the_platform(path):
    assert not platform_text_calls(path.read_text(encoding="utf-8"))


def test_there_are_sources_to_check():
    names = {p.name for p in SOURCES}
    assert {"session_start.py", "report.py", "cli.py", "privacy_scan.py", "relay.py"} <= names


# ---------------------------------------------------------------- stdin, stdout and stderr

@pytest.mark.parametrize("path", [p for p in ENTRY_POINTS if p.stem not in ("embedder", "vectorstore", "statusline")],
                         ids=lambda p: p.stem)
def test_every_script_sets_its_streams_first(path):
    """(embedder and vectorstore only have a developer's smoke test there; statusline reads and writes bytes.)"""
    main = next(n for n in ast.parse(path.read_text(encoding="utf-8")).body
                if isinstance(n, ast.If) and "__name__" in ast.unparse(n.test))
    calls = [ast.unparse(n) for n in main.body if not isinstance(n, (ast.Import, ast.ImportFrom))
             and "sys.path" not in ast.unparse(n)]
    assert calls[0] == "oscompat.utf8_stdio()"


# A platform whose pipes are not UTF-8, on any machine: PYTHONIOENCODING sets what Windows defaults to.
ANSI = {k: v for k, v in os.environ.items() if k != "PYTHONUTF8"} | {"PYTHONIOENCODING": "cp1252:strict"}


def test_utf8_stdio_reads_and_writes_utf8():
    code = ("import sys; sys.path.insert(0, sys.argv[1]); import oscompat; oscompat.utf8_stdio()\n"
            "t = sys.stdin.read(); print(ascii(t)); print(t); print(t, file=sys.stderr)")
    r = subprocess.run([sys.executable, "-B", "-c", code, str(ORCH / "hooks")], input=TEXT.encode("utf-8"),
                       capture_output=True, env=ANSI)
    out = r.stdout.decode("utf-8").splitlines()
    assert out == [ascii(TEXT), TEXT] and r.stderr.decode("utf-8").strip() == TEXT


def test_utf8_stdio_keeps_each_streams_error_handling():
    code = ("import sys; sys.path.insert(0, sys.argv[1]); before = [s.errors for s in (sys.stdin, sys.stdout, sys.stderr)]\n"
            "import oscompat; oscompat.utf8_stdio()\n"
            "assert before == [s.errors for s in (sys.stdin, sys.stdout, sys.stderr)], before")
    env = ANSI | {"PYTHONIOENCODING": "cp1252:backslashreplace"}
    r = subprocess.run([sys.executable, "-B", "-c", code, str(ORCH / "hooks")], capture_output=True, env=env, input=b"")
    assert r.returncode == 0, r.stderr


def test_the_synapse_command_prints_a_message_with_an_emoji():
    code = ("import sys; sys.path.insert(0, sys.argv[1])\n"
            "from orchestrator.integrations.synapse import cli\n"
            f"cli.cmd_status = lambda args: print({TEXT!r}) or 0\n"
            "sys.exit(cli.main(['status']))")
    r = subprocess.run([sys.executable, "-B", "-c", code, str(ORCH.parent)], capture_output=True, env=ANSI)
    assert (r.returncode, r.stdout.decode("utf-8").strip()) == (0, TEXT), r.stderr


def test_an_event_with_an_emoji_still_releases_the_fleet_claim(tmp_path):
    pytest.importorskip("tomllib")  # Fleet is off on Python 3.10
    (tmp_path / "fleet-sessions").mkdir()
    (tmp_path / "plumb.token").write_text("t\n", encoding="utf-8", newline="\n")
    claims = tmp_path / "fleet-sessions" / "plumb"
    claims.write_text("s1\n", encoding="utf-8", newline="\n")
    toml = tmp_path / "synapse.toml"
    toml.write_text('[synapse]\nbase_url = "http://127.0.0.1:9"\nhandle = "plumb"\n[fleet]\nenabled = true\n',
                    encoding="utf-8", newline="\n")
    env = {k: v for k, v in ANSI.items() if not k.startswith("MS4CC_")}
    env |= {"MS4CC_SYNAPSE_TOML": str(toml), "MS4CC_SYNAPSE_HOME": str(tmp_path), "MS4CC_FLEET_INLINE": "1"}
    event = {"session_id": "s1", "hook_event_name": "SessionEnd", "reason": "other", "cwd": f"/x/{TEXT}"}
    r = subprocess.run([sys.executable, "-B", str(ORCH / "fleet" / "report.py")], capture_output=True, env=env,
                       input=json.dumps(event, ensure_ascii=False).encode("utf-8"), timeout=60)
    assert r.returncode == 0 and claims.read_text(encoding="utf-8") == ""


# ---------------------------------------------------------------- the real hooks, default settings

@pytest.fixture
def store(tmp_path):
    """A copied engine with its own small store, so no hook here writes into this checkout."""
    orch = tmp_path / "orchestrator"
    for d in ("hooks", "lib", "integrations"):
        shutil.copytree(ORCH / d, orch / d, ignore=shutil.ignore_patterns("__pycache__"))
    (orch / "transcripts").mkdir()
    (orch / "memory").mkdir()

    def put(name: str, text: str) -> Path:
        (orch / name).write_text(text, encoding="utf-8", newline="\n")
        return orch / name
    put("IDENTITY.md", f"# Identity\nI am Test {TEXT}\n")
    put("USER.md", f"# User\nThe operator {TEXT}\n")
    put("LOG.md", f"# Log\n{TEXT}\n")
    put("memory/feedback_rule_one.md", f"---\nname: rule one\ndescription: one {TEXT}\ntype: feedback\ncritical: true\n"
                                       f"invariant: Always {TEXT}\nhits: 0\n---\n\nBody {TEXT}\n")
    return orch


def run_hook(orch: Path, name: str, payload: dict) -> str:
    """Run it where pipes are not UTF-8 (ANSI), as on Windows by default. Files opened without an
    encoding still use this machine's default: only Windows and the source check catch those."""
    env = {k: v for k, v in ANSI.items() if k != "CLAUDE_CODE_SESSION_ID"}
    env |= {"CLAUDE_CONFIG_DIR": str(orch.parent / "claude"), "EMBEDDER_BASE_URL": "http://127.0.0.1:9/v1"}
    r = subprocess.run([sys.executable, "-B", str(orch / "hooks" / name)], capture_output=True, env=env, cwd=orch.parent,
                       input=json.dumps(payload, ensure_ascii=False).encode("utf-8"), timeout=60)
    assert r.returncode == 0 and b"Traceback" not in r.stderr, r.stderr.decode("utf-8", "replace")
    return r.stdout.decode("utf-8")


def test_session_start_carries_every_character(store):
    out = json.loads(run_hook(store, "session_start.py", {"session_id": "t", "source": "startup", "cwd": str(store)}))
    context = out["hookSpecificOutput"]["additionalContext"]
    for line in (f"I am Test {TEXT}", f"The operator {TEXT}", f"Always {TEXT}"):
        assert line in context


def test_the_stop_hook_updates_a_memory_without_damaging_it(store):
    memory = store / "memory" / "feedback_rule_one.md"
    before = memory.read_bytes()
    transcript = store.parent / "claude" / "projects" / "-p" / "s1.jsonl"
    transcript.parent.mkdir(parents=True)
    said = {"type": "assistant", "message": {"role": "assistant", "content": [
        {"type": "text", "text": f"As feedback_rule_one.md says {TEXT}"}]}}
    transcript.write_text(json.dumps(said, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    run_hook(store, "session_end.py", {"session_id": "s1", "cwd": str(store)})
    after = memory.read_bytes()
    assert after != before and b"hits: 1" in after, "control: the hook must have rewritten the file"
    assert TEXT.encode() in after and after.count(TEXT.encode()) == before.count(TEXT.encode())
    assert b"\r" not in after, "a rewrite must not turn the file's line endings into CRLF"


def test_pre_compact_writes_a_handoff_session_start_can_read(store):
    transcript = store.parent / "t.jsonl"
    said = {"type": "user", "message": {"role": "user", "content": f"please check {TEXT}"}}
    transcript.write_text(json.dumps(said, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    (store / "transcripts" / ".handoff.md").write_text(f"# Handoff\nRIGHT NOW {TEXT}\n", encoding="utf-8", newline="\n")
    run_hook(store, "pre_compact.py", {"session_id": "t", "transcript_path": str(transcript), "cwd": str(store)})
    out = run_hook(store, "session_start.py", {"session_id": "t", "source": "compact", "cwd": str(store)})
    context = json.loads(out)["hookSpecificOutput"]["additionalContext"]
    assert f"RIGHT NOW {TEXT}" in context and f"please check {TEXT}" in context


# ---------------------------------------------------------------- files saved before everything was UTF-8

def _reads_cp1252() -> bool:
    sys.path.insert(0, str(ORCH / "hooks"))
    from textclean import _legacy_codec
    return _legacy_codec() == "cp1252"


western = pytest.mark.skipif(not _reads_cp1252(), reason="this machine's old code page isn't cp1252")


def as_cp1252(path: Path) -> None:
    """The file as Windows' old default saved it. (The emoji isn't in cp1252, so it goes.)"""
    path.write_bytes(path.read_text(encoding="utf-8").replace("🐧", "").encode("cp1252"))


@western
@pytest.mark.parametrize("name", ["IDENTITY.md", "USER.md", "LOG.md", "memory/feedback_rule_one.md"])
def test_session_start_reads_a_file_saved_in_cp1252(store, name):
    as_cp1252(store / name)
    out = json.loads(run_hook(store, "session_start.py", {"session_id": "t", "source": "startup", "cwd": str(store)}))
    context = out["hookSpecificOutput"]["additionalContext"]
    old = TEXT.replace("🐧", "").strip()
    for line in ("I am Test", "The operator", "Always", "# Log\n"):
        assert f"{line} {old}" in context or f"{line}{old}" in context
    assert "DEGRADED BOOT" not in context


@western
def test_session_start_reads_a_handoff_saved_in_cp1252(store):
    (store / "transcripts" / ".handoff.md").write_bytes("# Handoff\nRIGHT NOW — café\n".encode("cp1252"))
    out = json.loads(run_hook(store, "session_start.py", {"session_id": "t", "source": "compact", "cwd": str(store)}))
    assert "RIGHT NOW — café" in out["hookSpecificOutput"]["additionalContext"]


@western
def test_pre_compact_keeps_a_handoff_saved_in_cp1252(store):
    transcript = store.parent / "t.jsonl"
    said = {"type": "user", "message": {"role": "user", "content": f"please check {TEXT}"}}
    transcript.write_text(json.dumps(said, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    handoff = store / "transcripts" / ".handoff.md"
    handoff.write_bytes("# Handoff\nRIGHT NOW — café\n".encode("cp1252"))
    run_hook(store, "pre_compact.py", {"session_id": "t", "transcript_path": str(transcript), "cwd": str(store)})
    saved = handoff.read_text(encoding="utf-8")
    assert "RIGHT NOW — café" in saved and f"please check {TEXT}" in saved


@western
@pytest.mark.parametrize("name", ["IDENTITY.md", "USER.md", "LOG.md"])
def test_a_file_a_crash_ended_in_nuls_still_boots(store, name):
    (store / name).write_bytes("# Old — text\n".encode("cp1252") + b"\0" * 512)
    out = json.loads(run_hook(store, "session_start.py", {"session_id": "t", "source": "startup", "cwd": str(store)}))
    context = out["hookSpecificOutput"]["additionalContext"]
    assert "DEGRADED BOOT" not in context and "Old — text" in context and "\0" not in context


@pytest.mark.parametrize("text", ["# Handoff\nRIGHT NOW\n", "Привет\n", "Привет"])
@pytest.mark.parametrize("codec", ["utf-16-le", "utf-16-be"])
def test_pre_compact_sets_aside_a_handoff_it_cannot_read(store, text, codec):
    """In UTF-16, one line of Cyrillic holds no NUL byte but its newline's, at the very end."""
    transcript = store.parent / "t.jsonl"
    said = {"type": "user", "message": {"role": "user", "content": "please check"}}
    transcript.write_text(json.dumps(said) + "\n", encoding="utf-8", newline="\n")
    handoff = store / "transcripts" / ".handoff.md"
    written = ("\ufeff" + text).encode(codec)
    handoff.write_bytes(written)
    run_hook(store, "pre_compact.py", {"session_id": "t", "transcript_path": str(transcript), "cwd": str(store)})
    new = handoff.read_text(encoding="utf-8")
    assert "please check" in new and ".handoff.unreadable.md" in new, "the next session must be told where it is"
    assert (store / "transcripts" / ".handoff.unreadable.md").read_bytes() == written


def test_pre_compact_leaves_a_handoff_it_cannot_open(tmp_path, monkeypatch):
    sys.path.insert(0, str(ORCH / "hooks"))
    import pre_compact
    handoff = tmp_path / ".handoff.md"
    handoff.write_text("RIGHT NOW\n", encoding="utf-8", newline="\n")

    def locked(path):
        raise PermissionError(13, "sharing violation")
    monkeypatch.setattr(pre_compact, "HANDOFF_PATH", handoff)
    monkeypatch.setattr(pre_compact, "_recent_tail", lambda tp: "tail")
    monkeypatch.setattr(pre_compact, "read_user_text", locked)
    assert pre_compact._refresh_handoff_tail(tmp_path / "t.jsonl") is False
    assert handoff.read_text(encoding="utf-8") == "RIGHT NOW\n"


def test_a_log_that_is_not_text_still_boots(store):
    """Nothing ever rewrites the log, so it would stop every session."""
    (store / "LOG.md").write_bytes("# Log\n- old — entry\n".encode("cp1252") + b"\0" * 512 + b"- later entry\n")
    out = json.loads(run_hook(store, "session_start.py", {"session_id": "t", "source": "startup", "cwd": str(store)}))
    context = out["hookSpecificOutput"]["additionalContext"]
    assert "DEGRADED BOOT" not in context and "RECENT LOG" in context and "entry" in context


def test_a_rule_saved_with_a_byte_order_mark_still_loads(store):
    rule = store / "memory" / "feedback_rule_one.md"
    rule.write_bytes(b"\xef\xbb\xbf" + rule.read_bytes())
    out = json.loads(run_hook(store, "session_start.py", {"session_id": "t", "source": "startup", "cwd": str(store)}))
    assert f"Always {TEXT}" in out["hookSpecificOutput"]["additionalContext"]


@western
def test_the_stop_hook_saves_a_cp1252_memory_as_utf8(store):
    memory = store / "memory" / "feedback_rule_one.md"
    as_cp1252(memory)
    transcript = store.parent / "claude" / "projects" / "-p" / "s1.jsonl"
    transcript.parent.mkdir(parents=True)
    said = {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "As feedback_rule_one.md says"}]}}
    transcript.write_text(json.dumps(said) + "\n", encoding="utf-8", newline="\n")
    run_hook(store, "session_end.py", {"session_id": "s1", "cwd": str(store)})
    after = memory.read_text(encoding="utf-8")
    assert "hits: 1" in after and TEXT.replace("🐧", "").strip() in after


@western
def test_read_user_text(tmp_path):
    sys.path.insert(0, str(ORCH / "hooks"))
    from textclean import read_user_text
    f = tmp_path / "f"
    f.write_bytes("— new\r\n".encode("utf-8") + "— old\n".encode("cp1252"))
    assert read_user_text(f) == "— new\n— old\n"
    f.write_bytes("— UTF-16".encode("utf-16"))
    with pytest.raises(UnicodeDecodeError):
        read_user_text(f)


def test_read_user_text_uses_this_machines_old_code_page(tmp_path, monkeypatch):
    sys.path.insert(0, str(ORCH / "hooks"))
    import textclean
    monkeypatch.setattr(textclean, "_legacy_codec", lambda: "cp1251")
    f = tmp_path / "f"
    f.write_bytes("Правило — всегда\n".encode("cp1251"))
    assert textclean.read_user_text(f) == "Правило — всегда\n"


@pytest.mark.parametrize("code_page, codec", [(1251, "cp1251"), (932, "cp932"), (65001, "cp1252"), (99999, "cp1252")])
def test_the_old_code_page_is_the_one_windows_reports(monkeypatch, code_page, codec):
    """65001 is UTF-8, which has been tried by then; 99999 is one Python doesn't know."""
    import ctypes
    import types
    sys.path.insert(0, str(ORCH / "hooks"))
    import textclean
    windll = types.SimpleNamespace(kernel32=types.SimpleNamespace(GetACP=lambda: code_page))
    monkeypatch.setattr(ctypes, "windll", windll, raising=False)
    monkeypatch.setattr(textclean, "WINDOWS", True)
    assert textclean._legacy_codec() == codec


def test_a_python_without_ctypes_still_starts_every_hook(monkeypatch):
    """Windows can block its DLL. Every hook imports textclean, so that must not need ctypes."""
    code = "import sys; sys.modules['ctypes'] = None; sys.path.insert(0, sys.argv[1]); import textclean; print(textclean._legacy_codec())"
    r = subprocess.run([sys.executable, "-B", "-c", code, str(ORCH / "hooks")], capture_output=True)
    assert (r.returncode, r.stdout.strip()) == (0, b"cp1252"), r.stderr


@western
def test_the_frontmatter_migration_reads_a_file_saved_in_cp1252(tmp_path):
    memory = tmp_path / "feedback_old.md"
    memory.write_bytes("---\nname: old\ndescription: a — b\n---\n\nBody — café\n".encode("cp1252"))
    code = ("import sys; from pathlib import Path; sys.path[:0] = sys.argv[1:3]\n"
            "import migrate_frontmatter as m; m.migrate(Path(sys.argv[3]))")
    r = subprocess.run([sys.executable, "-B", "-c", code, str(ORCH / "hooks"), str(ORCH / "runbooks"), str(memory)],
                       capture_output=True, env=ANSI)
    assert r.returncode == 0 and "Body — café" in memory.read_text(encoding="utf-8"), r.stderr
