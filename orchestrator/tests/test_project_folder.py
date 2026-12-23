"""Every hook finds the folder Claude Code really uses for a project.

Claude Code turns every character that isn't a letter or digit into "-". The archive, handoff and
context-meter lookups replaced only "/", so they missed the folder of any project with a dot, an
underscore or a space in its path, and of every project on Windows."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

HOOKS = Path(__file__).resolve().parents[1] / "hooks"
sys.path.insert(0, str(HOOKS))

import claude_dirs  # noqa: E402
import pre_compact  # noqa: E402
import session_end  # noqa: E402
import user_prompt_submit  # noqa: E402

SID = "11111111-2222-3333-4444-555555555555"


@pytest.fixture
def session(tmp_path, monkeypatch):
    """A project whose path has a dot, an underscore and a space, with one transcript, in a
    CLAUDE_CONFIG_DIR that is not ~/.claude. Returns (project, transcript)."""
    config = tmp_path / "config"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    monkeypatch.setattr(session_end, "CLAUDE_PROJECTS_DIR", claude_dirs.config_dir() / "projects")
    project = tmp_path / "my.app_v2 final"
    project.mkdir()
    folder = "".join(c if c.isascii() and c.isalnum() else "-" for c in str(project))
    assert len(folder) <= 200, "this test needs a shorter temp path"
    transcript = config / "projects" / folder / f"{SID}.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text("{}\n")
    decoy = config / "projects" / "-another-project" / "other.jsonl"  # newer, and wrong
    decoy.parent.mkdir()
    decoy.write_text("{}\n")
    os.utime(transcript, (1_000_000, 1_000_000))
    return project, transcript


@pytest.mark.parametrize("sub", ["", "src"])
def test_the_checkpoint_finds_this_projects_transcript(session, monkeypatch, sub):
    project, transcript = session
    cwd = project / sub
    cwd.mkdir(exist_ok=True)
    monkeypatch.chdir(cwd)
    assert session_end.resolve_session_path({}, None) == transcript


@pytest.mark.parametrize("hook", [pre_compact, user_prompt_submit], ids=lambda m: m.__name__)
def test_the_handoff_and_the_meter_find_it_without_a_transcript_path(session, hook):
    project, transcript = session
    assert hook._resolve_transcript_path({"cwd": str(project)}) == transcript


def _session(config: Path, folder: str, name: str, cwd: Path, mtime: int) -> Path:
    path = config / "projects" / folder / f"{name}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"type": "summary"}) + "\n" + json.dumps({"type": "user", "cwd": str(cwd)}) + "\n")
    os.utime(path, (mtime, mtime))
    return path


@pytest.fixture
def twins(tmp_path, monkeypatch):
    """my_app and my-app, which Claude Code gives one folder. Only my-app has sessions in it."""
    config = tmp_path / "config"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    monkeypatch.setattr(session_end, "CLAUDE_PROJECTS_DIR", config / "projects")
    monkeypatch.setattr(session_end, "ORCHESTRATOR_DIR", tmp_path / "my_app" / "orchestrator")
    (tmp_path / "my_app").mkdir()
    (tmp_path / "my-app").mkdir()
    monkeypatch.chdir(tmp_path / "my_app")
    shared = claude_dirs.project_dir_names(tmp_path / "my-app")[0]
    theirs = _session(config, shared, "theirs", tmp_path / "my-app", 3_000_000)
    return tmp_path, config, shared, theirs


def test_a_lookalike_projects_session_is_not_taken(twins):
    """Launched from the parent folder, worked in my_app: the session is under the parent's name."""
    tmp_path, config, shared, _ = twins
    mine = _session(config, claude_dirs.project_dir_names(tmp_path)[0], "mine", tmp_path, 1_000_000)
    assert session_end.resolve_session_path({}, None) == mine
    for hook in (pre_compact, user_prompt_submit):
        assert hook._resolve_transcript_path({"cwd": str(tmp_path / "my_app")}) is None


def test_this_projects_older_session_wins_over_the_lookalikes_newer_one(twins):
    tmp_path, config, shared, _ = twins
    mine = _session(config, shared, "mine", tmp_path / "my_app", 1_000_000)
    assert session_end.resolve_session_path({}, None) == mine
    for hook in (pre_compact, user_prompt_submit):
        assert hook._resolve_transcript_path({"cwd": str(tmp_path / "my_app")}) == mine


def test_a_session_recorded_under_an_unrelated_path_still_counts(twins):
    tmp_path, config, shared, theirs = twins
    moved = _session(config, shared, "moved", tmp_path / "somewhere-else", 4_000_000)
    assert claude_dirs.newest_transcript(theirs.parent, tmp_path / "my_app") == moved


def test_a_trailing_separator_does_not_change_the_folder(tmp_path):
    assert claude_dirs.project_dir_names(f"{tmp_path}/") == claude_dirs.project_dir_names(tmp_path)
    assert claude_dirs.project_dir_names("/") == ["-"]


def test_a_path_that_is_not_valid_utf8_has_a_folder_name():
    assert claude_dirs.cc_sanitize("/srv/caf\udce9") == "-srv-caf-"


def test_session_end_reads_claude_config_dir(tmp_path):
    r = subprocess.run([sys.executable, "-B", "-c", "import session_end; print(session_end.CLAUDE_PROJECTS_DIR)"],
                       cwd=HOOKS, env=os.environ | {"CLAUDE_CONFIG_DIR": str(tmp_path)}, capture_output=True, text=True)
    assert r.stdout.strip() == str(tmp_path / "projects"), r.stderr


@pytest.mark.skipif(os.name != "nt", reason="a Windows path")
def test_a_windows_path_becomes_claude_codes_folder():
    assert claude_dirs.project_dir_names(r"C:\Users\alice\my-app") == ["C--Users-alice-my-app"]
    assert claude_dirs.project_dir_names(r"C:\my.app") == ["C--my-app", "C--my.app"]


# ---------------------------------------------------------------- no transcript for this project

@pytest.fixture(params=["my.app", "my_app", "my app"])
def elsewhere(request, tmp_path):
    """A project with no session of its own, a copied engine, and one session of another project."""
    engine = tmp_path / "engine" / "orchestrator"
    for d in ("hooks", "lib"):
        shutil.copytree(HOOKS.parent / d, engine / d, ignore=shutil.ignore_patterns("__pycache__"))
    (engine / "LOG.md").write_text("# Log\n")
    project = tmp_path / request.param
    project.mkdir()
    other = _session(tmp_path / "config", "-another-project", SID, tmp_path / "another", 3_000_000)
    return engine, project, other


def _run_session_end(engine: Path, project: Path, stdin: dict | None = None, checkpoint: bool = False, args=()):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CAIRN_", "CLAUDE_"))}
    env |= {"CLAUDE_CONFIG_DIR": str(engine.parents[1] / "config"), "PYTHONUTF8": "1"}
    if checkpoint:
        env["CAIRN_CHECKPOINT_MODE"] = "1"
    return subprocess.run([sys.executable, "-B", str(engine / "hooks" / "session_end.py"), *args], cwd=project, env=env,
                          input=json.dumps(stdin) if stdin else "", capture_output=True, encoding="utf-8")


def test_a_checkpoint_never_takes_another_projects_session(elsewhere):
    engine, project, other = elsewhere
    before = other.read_bytes(), other.stat().st_mtime_ns
    r = _run_session_end(engine, project, checkpoint=True)
    assert r.returncode == 1 and r.stderr.splitlines() == [
        f"[session_end] FAILED — No session transcript was found for {project}; run it with "
        "--cwd <the session's project folder> or --session-id <id>."], r.stderr
    assert not (engine / "transcripts").exists(), "it archived something"
    assert not (engine / "vectors.db").exists(), "it embedded something"
    assert (engine / "LOG.md").read_text() == "# Log\n"
    assert (other.read_bytes(), other.stat().st_mtime_ns) == before


def test_the_stop_hook_still_finds_its_session_by_id(elsewhere):
    """Claude Code sends the id on stdin, and that session can be in a folder no path here leads to."""
    engine, project, other = elsewhere
    r = _run_session_end(engine, project, {"session_id": SID, "cwd": str(project)})
    assert r.returncode == 0, r.stderr
    assert (engine / "transcripts" / f"{SID}.jsonl").read_bytes() == other.read_bytes()


def test_the_stop_hook_still_fails_on_an_id_that_is_nowhere(elsewhere):
    engine, project, _ = elsewhere
    r = _run_session_end(engine, project, {"session_id": "no-such-session", "cwd": str(project)})
    assert r.returncode == 1 and "no session JSONL found" in r.stderr and not (engine / "transcripts").exists()


@pytest.mark.parametrize("spelled", ["absolute", "relative"])
def test_an_explicit_cwd_is_final(elsewhere, spelled):
    """Both folders step 7 would otherwise try have a transcript. The one it was given has none."""
    engine, project, _ = elsewhere
    here = engine.parents[1] / "here"
    here.mkdir()
    config = engine.parents[1] / "config"
    for name, folder in (("current", here), ("install", engine.parent)):
        _session(config, claude_dirs.project_dir_names(folder)[0], name, folder, 2_000_000)
    given = str(project) if spelled == "absolute" else os.path.join("..", project.name)
    r = _run_session_end(engine, here, checkpoint=True, args=["--cwd", given])
    assert r.returncode == 1 and f"No session transcript was found for {project};" in r.stderr, r.stderr
    assert not (engine / "transcripts").exists() and not (engine / "vectors.db").exists()

    mine = _session(config, claude_dirs.project_dir_names(project)[0], "mine", project, 1_000_000)
    _run_session_end(engine, here, args=["--cwd", given])
    archived = list((engine / "transcripts").glob("*.jsonl"))
    assert [p.name for p in archived] == ["mine.jsonl"] and archived[0].read_bytes() == mine.read_bytes()


def test_a_session_started_above_the_explicit_cwd_is_used(elsewhere):
    """Launched in the parent, worked in the project. The newer transcripts of the current folder
    and the install folder are not taken instead."""
    engine, project, _ = elsewhere
    root = engine.parents[1]
    here = root / "here"
    here.mkdir()
    for name, folder in (("current", here), ("install", engine.parent)):
        _session(root / "config", claude_dirs.project_dir_names(folder)[0], name, folder, 2_000_000)
    parents = _session(root / "config", claude_dirs.project_dir_names(root)[0], "parents", root, 1_000_000)
    r = _run_session_end(engine, here, args=["--cwd", str(project)])
    assert r.returncode == 0, r.stderr
    archived = list((engine / "transcripts").glob("*.jsonl"))
    assert [p.name for p in archived] == ["parents.jsonl"] and archived[0].read_bytes() == parents.read_bytes()
