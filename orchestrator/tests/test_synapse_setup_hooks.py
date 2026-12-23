"""`synapse setup` writes its two hooks where Claude Code reads them, spelled as bootstrap.sh does."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from orchestrator.integrations.synapse import cli  # noqa: E402
from orchestrator.lib import hook_commands  # noqa: E402


def commands(settings: Path) -> list[str]:
    data = json.loads(settings.read_text(encoding="utf-8"))
    return [h["command"] for groups in data["hooks"].values() for g in groups for h in g["hooks"]]


def test_the_hooks_go_into_claude_config_dir_once(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "config"))
    cli._merge_synapse_hooks_into_settings()
    cli._merge_synapse_hooks_into_settings()
    found = commands(tmp_path / "config" / "settings.json")
    assert [c.rsplit("/", 1)[1].strip('"') for c in found] == ["synapse_session_start.py", "synapse_user_prompt_submit.py"]


def test_a_windows_path_is_written_as_git_bash_names_it():
    assert hook_commands.shell_path("C:/Users/alice/proj/orchestrator") == "/c/Users/alice/proj/orchestrator"
    assert hook_commands.shell_path("/opt/proj/orchestrator") == "/opt/proj/orchestrator"


@pytest.mark.parametrize("folder", ["plain", "with a space", "O'Neil", "José", "x$HOME", "tick`id`"])
def test_the_shell_runs_the_command_it_wrote(tmp_path, monkeypatch, folder):
    orch = tmp_path / folder / "orchestrator"
    (orch / ".venv" / "bin").mkdir(parents=True)
    (orch / ".venv" / "bin" / "python").write_text(f'#!/bin/sh\nexec "{Path(sys.executable).as_posix()}" "$@"\n', encoding="utf-8", newline="\n")
    (orch / ".venv" / "bin" / "python").chmod(0o755)
    (orch / "hooks").mkdir()
    (orch / "hooks" / "synapse_session_start.py").write_text("print('it ran')\n")
    monkeypatch.setattr(cli, "_ORCHESTRATOR_DIR", orch)
    command = cli._hook_command("synapse_session_start.py")
    assert ('"' in command) == (folder != "plain")
    from test_install_lays_down_every_hook_file import bash
    r = subprocess.run([bash(), "-c", command], capture_output=True, text=True, encoding="utf-8", env=dict(os.environ))
    assert r.stdout.strip() == "it ran", r.stderr


def folder_link(target: Path, link: Path) -> None:
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


def setup_over(tmp_path, monkeypatch, command: str) -> list[str]:
    """The SessionStart commands after setup runs over settings that hold `command`."""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "config"))
    (tmp_path / "config").mkdir()
    settings = tmp_path / "config" / "settings.json"
    settings.write_text(json.dumps({"hooks": {"SessionStart": [{"matcher": "*", "hooks": [{"type": "command", "command": command}]}]}}),
                        encoding="utf-8", newline="\n")
    cli._merge_synapse_hooks_into_settings()
    return [c for c in commands(settings) if "user_prompt" not in c]


def test_a_hook_bootstrap_wrote_through_a_link_is_not_added_again(tmp_path, monkeypatch):
    orch = tmp_path / "real" / "orchestrator"
    orch.mkdir(parents=True)
    folder_link(tmp_path / "real", tmp_path / "link")
    monkeypatch.setattr(cli, "_ORCHESTRATOR_DIR", orch)
    link = (tmp_path / "link" / "orchestrator").as_posix()
    there = f"{link}/.venv/bin/python {link}/hooks/synapse_session_start.py"
    assert setup_over(tmp_path, monkeypatch, there) == [there]


def test_a_users_script_run_with_our_python_is_kept(tmp_path, monkeypatch):
    orch = tmp_path / "orchestrator"
    orch.mkdir()
    monkeypatch.setattr(cli, "_ORCHESTRATOR_DIR", orch)
    mine = f"{orch.as_posix()}/.venv/bin/python /home/me/hooks/synapse_session_start.py"
    assert setup_over(tmp_path, monkeypatch, mine) == [mine, cli._hook_command("synapse_session_start.py")]


@pytest.mark.skipif(os.name != "nt", reason="only Windows has C:\\ paths")
def test_an_older_setups_backslash_command_is_replaced(tmp_path, monkeypatch):
    orch = tmp_path / "orchestrator"
    orch.mkdir()
    monkeypatch.setattr(cli, "_ORCHESTRATOR_DIR", orch)
    old = f"{orch}/.venv/bin/python {orch}/hooks/synapse_session_start.py"
    assert setup_over(tmp_path, monkeypatch, old) == [cli._hook_command("synapse_session_start.py")]


@pytest.mark.parametrize("content", [b'{"theme": "dark",}', '{"name": "Jos\u00e9"}'.encode("cp1252"), b"[]"],
                         ids=["not valid JSON", "not UTF-8", "not an object"])
def test_settings_that_cannot_be_read_are_never_written_over(tmp_path, monkeypatch, content):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    settings = tmp_path / "settings.json"
    settings.write_bytes(content)
    with pytest.raises(SystemExit, match="left as it is"):
        cli._merge_synapse_hooks_into_settings()
    assert settings.read_bytes() == content and list(tmp_path.iterdir()) == [settings]


def test_settings_with_a_byte_order_mark_keep_what_they_hold(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    settings = tmp_path / "settings.json"
    settings.write_bytes(b"\xef\xbb\xbf" + b'{"theme": "dark"}')
    cli._merge_synapse_hooks_into_settings()
    assert json.loads(settings.read_text(encoding="utf-8"))["theme"] == "dark" and len(commands(settings)) == 2


@pytest.mark.parametrize("root, module", [("", "orchestrator.integrations.synapse.cli"), ("orchestrator", "integrations.synapse.cli")])
def test_the_command_line_imports_from_either_root(root, module):
    repo = Path(cli.__file__).resolve().parents[3]
    r = subprocess.run([sys.executable, "-B", "-c", f"import {module}"], cwd=repo / root, capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0, r.stderr
