"""A consumer install (install.sh, as /ms4cc-update's sync runs it) holds every file the settings
fragment points a hook at, and the jq filter bootstrap merges settings with.

0.5.0's install.sh mirrored hooks/, integrations/, runbooks/ and templates/ but not lib/ (so
bootstrap's merge stopped with "Could not open .../lib/merge-settings.jq") nor fleet/ (which the
0.6.0 fragment wires on 15 events). This lays down a real install from this checkout and checks
every `$ORCHESTRATOR_DIR/...` path the fragment names, so a new hook file can't be left out again.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]


def fragment_paths() -> set[str]:
    text = (REPO / "orchestrator" / "settings.fragment.json").read_text()
    json.loads(text)  # it is valid JSON
    return set(re.findall(r"\$ORCHESTRATOR_DIR/([A-Za-z0-9_./-]+\.(?:py|sh|jq))", text))


@pytest.fixture(scope="module")
def installed(tmp_path_factory) -> Path:
    if not shutil.which("rsync"):
        pytest.skip("install.sh mirrors with rsync")
    project = tmp_path_factory.mktemp("consumer")
    run = subprocess.run(
        ["bash", str(REPO / "install.sh"), "--source", str(REPO), "--project", str(project), "--no-bootstrap"],
        capture_output=True, text=True, timeout=300,
    )
    assert run.returncode == 0, run.stdout[-2000:] + run.stderr[-2000:]
    return project / "orchestrator"


def test_the_fragment_names_hook_files():
    paths = fragment_paths()
    assert "hooks/session_start.py" in paths and "fleet/report.py" in paths


def test_every_file_a_hook_points_at_is_installed(installed):
    missing = sorted(p for p in fragment_paths() if not (installed / p).is_file())
    assert not missing, f"the fragment wires hooks to files a consumer install lacks: {missing}"


def test_bootstraps_settings_merge_filter_is_installed(installed):
    assert (installed / "lib" / "merge-settings.jq").is_file()
    assert "lib/merge-settings.jq" in (REPO / "orchestrator" / "bootstrap.sh").read_text()


def test_the_fleet_reporter_imports_what_it_needs(installed):
    # The reporter and the modules it is built from are all installed.
    for name in ("common.py", "report.py", "redact.py", "activity.py", "statusline.py"):
        assert (installed / "fleet" / name).is_file(), name
