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


def _set_home(monkeypatch, home: Path) -> None:
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(home))


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    """Each test's folder is below the home folder, wherever this machine keeps temporary files."""
    _set_home(monkeypatch, tmp_path.parent)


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


# ---------------------------------------------------------------- look-alikes that are harder to tell apart

@pytest.fixture
def cased(tmp_path):
    """my_app and My.App, whose folders are one folder on a volume that ignores letter case."""
    (tmp_path / "PROBE").mkdir()
    if not (tmp_path / "probe").exists():
        pytest.skip("this volume tells letter case apart")
    for name in ("my_app", "My.App"):
        (tmp_path / name).mkdir()
    folder = claude_dirs.project_dir_names(tmp_path / "my_app")[0]
    _session(tmp_path / "config", folder, "theirs", tmp_path / "My.App", 3_000_000)
    return tmp_path, folder


def test_a_lookalike_in_other_letter_case_is_not_taken(cased):
    root, folder = cased
    where = root / "config" / "projects" / folder
    assert claude_dirs.newest_transcript(where, root / "my_app") is None
    mine = _session(root / "config", folder, "mine", root / "my_app", 1_000_000)
    assert claude_dirs.newest_transcript(where, root / "my_app") == mine


def test_this_projects_session_recorded_in_other_letter_case_is_its_own(cased):
    root, folder = cased
    mine = _session(root / "config", folder, "mine", root / "MY_APP", 1_000_000)
    assert claude_dirs.newest_transcript(mine.parent, root / "my_app") == mine


@pytest.mark.parametrize("opening", ["one record over 1 MiB", "60 short records"])
def test_a_lookalike_is_recognised_however_its_transcript_opens(twins, opening):
    tmp_path, _, _, theirs = twins
    head = [{"type": "user", "image": "A" * (1 << 20), "cwd": str(tmp_path / "my-app")}] if "MiB" in opening else (
        [{"type": "summary"}] * 60 + [{"type": "user", "cwd": str(tmp_path / "my-app")}])
    theirs.write_text("".join(json.dumps(r) + "\n" for r in head))
    assert claude_dirs.newest_transcript(theirs.parent, tmp_path / "my_app") is None


def _link(link: Path, target: Path) -> None:
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(target), str(link))  # a symlink needs a privilege there
    else:
        link.symlink_to(target, target_is_directory=True)


@pytest.mark.parametrize("recorded", ["target", "link"])
def test_an_explicit_cwd_that_is_a_link_finds_its_project(elsewhere, recorded):
    engine, project, _ = elsewhere
    link = engine.parents[1] / "a-link"
    _link(link, project)
    started = project if recorded == "target" else link
    _session(engine.parents[1] / "config", claude_dirs.project_dir_names(started)[0], "mine", started, 1_000_000)
    r = _run_session_end(engine, engine.parent, args=["--cwd", str(link)])
    assert r.returncode == 0, r.stderr
    assert [p.name for p in (engine / "transcripts").glob("*.jsonl")] == ["mine.jsonl"]


def _context_report(root: Path, cwd: Path, *args: str):
    return subprocess.run([sys.executable, "-B", str(HOOKS.parent / "runbooks" / "context_report.py"), *args], cwd=cwd,
                          env=os.environ | {"CLAUDE_CONFIG_DIR": str(root / "config"), "PYTHONUTF8": "1"},
                          capture_output=True, encoding="utf-8")


def test_the_context_report_never_measures_another_projects_session(twins):
    tmp_path, config, shared, theirs = twins
    r = _context_report(tmp_path, tmp_path / "my_app")
    assert r.returncode == 2 and "no transcript for" in r.stderr and "transcript:" not in r.stdout, r.stderr
    _session(config, claude_dirs.project_dir_names(tmp_path)[0], "above", tmp_path, 1_000_000)
    r = _context_report(tmp_path, tmp_path / "my_app")
    assert r.returncode == 0 and "transcript: above.jsonl" in r.stdout, r.stderr
    r = _context_report(tmp_path, tmp_path / "my_app", "--project-dir", str(theirs.parent))
    assert r.returncode == 0 and "transcript: theirs.jsonl" in r.stdout, r.stderr


# ---------------------------------------------------------------- the search up stops before the home folder

@pytest.fixture
def under_home(elsewhere, monkeypatch):
    """The home folder has a session of its own; the project below it has none."""
    engine, project, _ = elsewhere
    root = engine.parents[1]
    _set_home(monkeypatch, root)
    _session(root / "config", claude_dirs.project_dir_names(root)[0], "homes", root, 3_000_000)
    _session(root / "config", claude_dirs.project_dir_names(root.parent)[0], "above", root.parent, 3_000_000)
    return engine, project, root


@pytest.mark.parametrize("args", [[], ["--cwd", "."]], ids=["current folder", "explicit cwd"])
def test_the_home_folders_session_is_not_taken_for_a_project(under_home, args):
    engine, project, _ = under_home
    r = _run_session_end(engine, project, checkpoint=True, args=args)
    assert r.returncode == 1 and f"No session transcript was found for {project};" in r.stderr, r.stderr
    assert not (engine / "transcripts").exists() and not (engine / "vectors.db").exists()


@pytest.mark.parametrize("args", [[], ["--cwd", "."]], ids=["current folder", "explicit cwd"])
def test_the_home_folder_itself_is_looked_in_when_named(under_home, args):
    engine, _, root = under_home
    r = _run_session_end(engine, root, args=args)
    assert r.returncode == 0, r.stderr
    assert [p.name for p in (engine / "transcripts").glob("*.jsonl")] == ["homes.jsonl"]


@pytest.mark.parametrize("args", [[], ["--cwd", "."]], ids=["current folder", "explicit cwd"])
def test_a_parent_below_the_home_folder_is_still_used(under_home, args):
    engine, project, root = under_home
    sub = project / "src" / "deep"
    sub.mkdir(parents=True)
    _session(root / "config", claude_dirs.project_dir_names(project)[0], "mine", project, 1_000_000)
    r = _run_session_end(engine, sub, args=args)
    assert r.returncode == 0, r.stderr
    assert [p.name for p in (engine / "transcripts").glob("*.jsonl")] == ["mine.jsonl"]


@pytest.mark.parametrize("args", [[], ["--cwd", "."]], ids=["current folder", "explicit cwd"])
@pytest.mark.parametrize("where, used", [("inside", True), ("outside", False)])
def test_a_parents_session_is_used_only_inside_home(elsewhere, monkeypatch, where, used, args):
    """The same project with a session in its parent, once below the home folder and once not."""
    engine, _, _ = elsewhere
    root = engine.parents[1]
    home = root / "home"
    parent = (home if where == "inside" else root) / "work"
    project = parent / "app"
    project.mkdir(parents=True)
    home.mkdir(exist_ok=True)
    _set_home(monkeypatch, home)
    _session(root / "config", claude_dirs.project_dir_names(parent)[0], "parents", parent, 1_000_000)
    r = _run_session_end(engine, project, args=args)
    archived = [p.name for p in (engine / "transcripts").glob("*.jsonl")]
    assert (r.returncode, archived) == ((0, ["parents.jsonl"]) if used else (1, [])), r.stderr
