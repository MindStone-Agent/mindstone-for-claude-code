"""The engine starts on Windows: no hook needs a module or call Windows doesn't have.

These run on every platform. The import check reads the source, so a POSIX-only import added
on a Mac fails here on the Mac, not later on someone's Windows machine."""
from __future__ import annotations

import ast
import errno
import os
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest

ORCH = Path(__file__).resolve().parents[1]
HOOKS = ORCH / "hooks"
sys.path.insert(0, str(HOOKS))
sys.path.insert(0, str(ORCH))

import oscompat  # noqa: E402

POSIX_ONLY = {"fcntl", "grp", "posix", "pty", "pwd", "resource", "syslog", "termios", "tty"}
ENGINE = sorted(p for d in ("hooks", "fleet", "integrations") for p in (ORCH / d).rglob("*.py"))


def unguarded_posix_imports(source: str) -> list[str]:
    """POSIX-only modules imported at import time, outside a `try`."""
    found = []
    for node in ast.parse(source).body:
        if isinstance(node, ast.Import):
            found += [a.name for a in node.names if a.name in POSIX_ONLY]
        elif isinstance(node, ast.ImportFrom) and node.module in POSIX_ONLY:
            found.append(node.module)
    return found


def test_the_import_check_can_fail():
    assert unguarded_posix_imports("import os\nimport fcntl\n") == ["fcntl"]
    assert unguarded_posix_imports("from pwd import getpwuid\n") == ["pwd"]
    assert unguarded_posix_imports("try:\n    import fcntl\nexcept ImportError:\n    fcntl = None\n") == []


@pytest.mark.parametrize("path", ENGINE, ids=lambda p: p.relative_to(ORCH).as_posix())
def test_no_engine_file_needs_a_posix_only_module(path):
    assert not unguarded_posix_imports(path.read_text(encoding="utf-8"))


@pytest.mark.parametrize("name", ["session_start", "session_end", "pre_compact", "post_tool_handoff",
                                  "user_prompt_submit", "transcript_mirror"])
def test_every_hook_imports_here(name):
    r = subprocess.run([sys.executable, "-B", "-c", f"import {name}"], cwd=HOOKS, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


# ---------------------------------------------------------------- the lock

def _hold(path: Path) -> subprocess.Popen:
    child = subprocess.Popen([sys.executable, "-B", "-c", textwrap.dedent("""
        import os, sys
        sys.path.insert(0, sys.argv[1])
        import oscompat
        fd = os.open(sys.argv[2], os.O_RDWR | os.O_CREAT)
        oscompat.lock(fd)
        print("held", flush=True)
        sys.stdin.read()
    """), str(HOOKS), str(path)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    assert child.stdout.readline().strip() == "held"
    return child


def test_a_lock_excludes_another_process_and_ends_with_it(tmp_path):
    path = tmp_path / "state"
    path.write_text("content")
    child = _hold(path)
    fd = os.open(path, os.O_RDWR)
    try:
        with pytest.raises(BlockingIOError):
            oscompat.try_lock(fd)
        assert path.read_text() == "content", "a held lock must not stop another process reading the file"
        child.kill()
        child.wait(10)
        deadline = time.monotonic() + 5
        while True:
            try:
                oscompat.try_lock(fd)
                break
            except BlockingIOError:
                assert time.monotonic() < deadline, "the lock outlived its process"
                time.sleep(0.02)
    finally:
        os.close(fd)
        child.kill()


def test_a_lock_waits_and_leaves_position_and_size_alone(tmp_path):
    path = tmp_path / "state"
    path.write_bytes(b"0123456789")
    child = _hold(path)
    fd = os.open(path, os.O_RDWR)
    try:
        os.lseek(fd, 4, os.SEEK_SET)
        released = []

        def release() -> None:
            released.append(True)
            child.stdin.close()  # the child exits, and its lock goes with it
        threading.Timer(0.5, release).start()
        oscompat.lock(fd)
        assert released, "lock() returned while another process held the lock"
        other = os.open(path, os.O_RDWR)
        with pytest.raises(BlockingIOError):  # and it is really held now
            oscompat.try_lock(other)
        os.close(other)
        assert os.read(fd, 3) == b"456" and path.stat().st_size == 10
    finally:
        os.close(fd)
        child.wait(10)


def test_a_real_error_is_not_taken_for_a_held_lock(tmp_path, monkeypatch):
    """lock() retries while the lock is held, so an error that never clears would hang the hook."""
    fd = os.open(tmp_path / "l", os.O_RDWR | os.O_CREAT)

    def fail(*args):
        raise OSError(errno.EINVAL, "not a lock conflict")
    module, call = (oscompat.msvcrt, "locking") if os.name == "nt" else (oscompat.fcntl, "flock")
    monkeypatch.setattr(module, call, fail)
    try:
        with pytest.raises(OSError) as e:
            oscompat.lock(fd)
        assert e.value.errno == errno.EINVAL
    finally:
        os.close(fd)


@pytest.mark.skipif(os.name != "nt", reason="Windows process flags")
def test_a_detached_child_opens_no_console_window():
    flags = oscompat.detached()["creationflags"]
    assert flags & subprocess.CREATE_NO_WINDOW and flags & subprocess.CREATE_NEW_PROCESS_GROUP


def test_closing_the_descriptor_releases_the_lock(tmp_path):
    a = os.open(tmp_path / "l", os.O_RDWR | os.O_CREAT)
    oscompat.try_lock(a)
    os.close(a)
    b = os.open(tmp_path / "l", os.O_RDWR)
    oscompat.try_lock(b)
    os.close(b)


def test_a_detached_child_outlives_its_parent(tmp_path):
    done = tmp_path / "done"
    code = textwrap.dedent("""
        import subprocess, sys
        sys.path.insert(0, sys.argv[1])
        import oscompat
        subprocess.Popen([sys.executable, "-c", "import sys, time, pathlib; time.sleep(0.5); pathlib.Path(sys.argv[1]).write_text('x')",
                          sys.argv[2]], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         **oscompat.detached())
    """)
    subprocess.run([sys.executable, "-B", "-c", code, str(HOOKS), str(done)], check=True, timeout=30)
    deadline = time.monotonic() + 15
    while not done.exists():
        assert time.monotonic() < deadline, "the detached child never finished"
        time.sleep(0.05)


def test_the_watchdog_starts_its_detached_child(tmp_path, monkeypatch, capsys):
    """A failure to start it is only a line on stderr, so nothing else would notice."""
    import user_prompt_submit as ups
    done = tmp_path / "done.json"
    hook = tmp_path / "session_end.py"
    hook.write_text(f"import pathlib, sys\npathlib.Path({str(done)!r}).write_text(sys.stdin.read())\n")
    monkeypatch.setattr(ups, "SESSION_END_HOOK", hook)
    ups._fork_session_end({"session_id": "s1", "cwd": str(tmp_path)})
    assert capsys.readouterr().err == ""
    deadline = time.monotonic() + 15
    while not (done.exists() and "s1" in done.read_text()):
        assert time.monotonic() < deadline, "the watchdog's child never ran"
        time.sleep(0.05)


# ---------------------------------------------------------------- Fleet and Synapse

def test_fleet_is_off_where_there_is_no_fork(tmp_path, monkeypatch):
    from fleet import common as c
    config = tmp_path / "synapse.toml"
    config.write_text('[synapse]\nbase_url = "https://synapse.example"\nhandle = "me"\n[fleet]\nenabled = true\n')
    (tmp_path / "me.token").write_text("t")
    monkeypatch.setattr(c, "CONFIG_PATH", config)
    monkeypatch.setattr(c, "HOME_SYNAPSE", tmp_path)
    monkeypatch.delenv("MS4CC_FLEET_INLINE", raising=False)
    monkeypatch.setattr(c.os, "fork", lambda: 0, raising=False)
    assert c.fleet_config() is not None and c.bootstrap_state() == "on"  # control: this config is on
    monkeypatch.delattr(c.os, "fork")
    assert c.fleet_config() is None and c.bootstrap_state() == "off"


def test_the_fleet_hook_is_silent_and_exits_0():
    r = subprocess.run([sys.executable, "-B", str(ORCH / "fleet" / "report.py")], input="{}",
                       env=os.environ | {"MS4CC_SYNAPSE_TOML": os.devnull}, capture_output=True, text=True)
    assert (r.returncode, r.stdout, r.stderr) == (0, "", "")


def test_another_module_named_hooks_does_not_stop_the_fleet_hook(tmp_path):
    (tmp_path / "hooks.py").write_text("")
    r = subprocess.run([sys.executable, "-B", str(ORCH / "fleet" / "report.py")], input="{}",
                       env=os.environ | {"MS4CC_SYNAPSE_TOML": os.devnull, "PYTHONPATH": str(tmp_path)},
                       capture_output=True, text=True)
    assert (r.returncode, r.stderr) == (0, "")


@pytest.mark.parametrize("name", ["session_start", "user_prompt_submit"])
def test_a_hook_loads_without_its_own_folder_on_the_path(name):
    code = "import runpy, sys; runpy.run_path(sys.argv[1], run_name='x')"
    r = subprocess.run([sys.executable, "-B", "-I", "-c", code, str(HOOKS / f"{name}.py")], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def _read_session_id(stdin, wait: float) -> tuple[str, float]:
    code = ("import sys, time; sys.path.insert(0, sys.argv[1])\n"
            "from orchestrator.integrations.synapse.state import read_session_id_from_stdin as read\n"
            "t = time.monotonic(); sid = read(float(sys.argv[2])); print(sid, time.monotonic() - t)")
    out = subprocess.run([sys.executable, "-B", "-c", code, str(ORCH.parent), str(wait)], stdin=stdin,
                         capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    sid, took = out.stdout.split()
    return sid, float(took)


def test_the_session_id_is_read_from_a_file_and_an_empty_stdin(tmp_path):
    path = tmp_path / "in.json"
    path.write_text('{"session_id": "from-a-file"}')
    with path.open() as f:
        assert _read_session_id(f, 5)[0] == "from-a-file"
    assert _read_session_id(subprocess.DEVNULL, 5)[0] == "None"


def test_a_silent_pipe_is_given_up_when_the_wait_ends():
    r, w = os.pipe()  # nothing is written, and it stays open
    try:
        sid, took = _read_session_id(r, 0.3)
        assert sid == "None" and 0.25 < took < 5
    finally:
        os.close(r)
        os.close(w)


@pytest.mark.skipif(os.name != "nt", reason="the uid and mode checks have their own tests elsewhere")
def test_the_page_share_refuses_a_junction(tmp_path):
    import _winapi
    import session_start as ss
    (tmp_path / "real").mkdir()
    _winapi.CreateJunction(str(tmp_path / "real"), str(tmp_path / "junction"))
    assert ss._private_folder(tmp_path / "real") and not ss._private_folder(tmp_path / "junction")


@pytest.mark.parametrize("close", [True, False], ids=["closed", "left-open"])
def test_the_session_id_is_read_from_the_hooks_pipe(close):
    """select() can't wait on a pipe on Windows: every session then shared one Synapse cursor."""
    code = ("import sys; sys.path.insert(0, sys.argv[1])\n"
            "from orchestrator.integrations.synapse.state import read_session_id_from_stdin as read\n"
            "print('waiting', flush=True); print(read(10))")
    child = subprocess.Popen([sys.executable, "-B", "-c", code, str(ORCH.parent)],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    assert child.stdout.readline().strip() == "waiting"
    time.sleep(0.5)  # the harness can write after the hook has started waiting
    child.stdin.write('{"session_id": "abc-123"}')
    child.stdin.flush()
    if close:
        child.stdin.close()
    t0 = time.monotonic()
    assert child.stdout.readline().strip() == "abc-123"
    assert time.monotonic() - t0 < 8, "it waited for the pipe to close"
    if not close:
        child.stdin.close()
    child.wait(10)
