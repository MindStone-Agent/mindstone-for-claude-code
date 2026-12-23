"""Where Claude Code keeps its files: the config folder, and the folder it names after a project.

Every hook that looks for a transcript or a memory index uses these, so they spell the folder as
Claude Code does. Replacing only "/" missed the folder for any path holding a dot, an
underscore or a space, and for every path on Windows (C:\\Users\\alice\\app).
"""
from __future__ import annotations

import json
import os
from pathlib import Path


def config_dir() -> Path:
    """Claude Code's config folder: CLAUDE_CONFIG_DIR when it is set, else ~/.claude."""
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude").expanduser()


CC_NAME_MAX = 200  # Claude Code cuts a longer folder name to this and appends a hash of the path
_BASE36 = "0123456789abcdefghijklmnopqrstuvwxyz"


def cc_sanitize(path: str) -> str:
    """Claude Code's folder name for a path under <config dir>/projects. Every UTF-16 code unit
    that is not [A-Za-z0-9] becomes "-", so a character outside the BMP (two units) becomes "--":
    /Users/alice/my.app -> -Users-alice-my-app. A name over CC_NAME_MAX characters is cut to
    CC_NAME_MAX and gets "-" plus abs(h) in base 36 appended, where h is the 31-multiplier string
    hash over the path's UTF-16 units in signed 32-bit arithmetic (JavaScript's `h = (h << 5) - h
    + c | 0`)."""
    raw = path.encode("utf-16-le", "surrogatepass")  # a file name that isn't valid UTF-8 holds a surrogate
    code_units = [int.from_bytes(raw[i:i + 2], "little") for i in range(0, len(raw), 2)]
    name = "".join(chr(u) if u < 128 and chr(u).isalnum() else "-" for u in code_units)
    if len(name) <= CC_NAME_MAX:
        return name
    h = 0
    for u in code_units:
        h = (31 * h + u) & 0xFFFFFFFF
    h = abs(h - (1 << 32) if h & 0x80000000 else h)
    digits = ""
    while True:
        h, r = divmod(h, 36)
        digits = _BASE36[r] + digits
        if not h:
            break
    return f"{name[:CC_NAME_MAX]}-{digits}"


def project_dir_names(root: Path | str) -> list[str]:
    """The folder names to look for under <config dir>/projects: Claude Code's (cc_sanitize),
    then the separator-only spelling (/ -> -) when it differs and is no longer than Claude Code's
    cap. On Windows both separators and the drive's colon are replaced in it: C:\\my.app -> C--my.app.
    The folders on this install only show "/" -> "-", so both spellings agree there."""
    s = str(root)
    bare = s.rstrip("/\\" if os.name == "nt" else "/")
    if bare and not bare.endswith(":"):  # "/" and "C:\\" are roots, not trailing separators
        s = bare
    names = [cc_sanitize(s)]
    slash = s.replace("/", "-")
    if os.name == "nt":
        slash = slash.replace("\\", "-").replace(":", "-")
    if slash not in names and len(slash) <= CC_NAME_MAX:
        names.append(slash)
    return names


def _started_in(transcript: Path) -> str | None:
    """The folder the session was started in: the first "cwd" its transcript records, or None.

    Reads whole lines: a first prompt with a pasted image is one line of several MiB, and cutting it
    lost the cwd. Stops after 50 lines and 1 MiB, both, so a resumed session that opens with many
    short summary lines is still read far enough."""
    try:
        with transcript.open("rb") as f:
            size = 0
            for n, line in enumerate(f):
                if n >= 50 and size >= 1 << 20:
                    break
                size += len(line)
                try:
                    cwd = json.loads(line).get("cwd")
                except (ValueError, AttributeError):
                    continue
                if isinstance(cwd, str) and cwd:
                    return cwd
    except OSError:
        pass
    return None


def _same_folder(a: Path | str, b: Path | str) -> bool:
    """One folder under two spellings: a link, or other letter case where the volume ignores case.
    A folder that is gone can only be compared by its spelling."""
    if os.path.normcase(os.path.normpath(a)) == os.path.normcase(os.path.normpath(b)):
        return True
    try:
        return os.path.samefile(a, b)
    except (OSError, ValueError):
        return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))


def newest_transcript(folder: Path, project: Path | str) -> Path | None:
    """The most recent transcript in `folder` that isn't another project's.

    Claude Code gives my_app, my.app and my-app the same folder, and My.App too where the volume
    ignores letter case. So a transcript is passed over when it says it started in a different
    project whose path gets this same name. One that names no folder, or a folder with some other
    name (the session moved), still counts."""
    name = project_dir_names(project)[0].casefold()
    found = sorted(folder.glob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
    for transcript in found:
        cwd = _started_in(transcript)
        if cwd is None or _same_folder(cwd, project) or project_dir_names(cwd)[0].casefold() != name:
            return transcript
    return None


def _parents_below_home(folder: Path | str) -> list[Path]:
    """The folders above `folder`, nearest first, that are below the home folder."""
    parents = list(Path(folder).parents)
    for i, parent in enumerate(parents):
        if _same_folder(parent, Path.home()):
            return parents[:i]
    return []


def find_transcript(projects: Path, cwds: list[str]) -> Path | None:
    """The newest transcript of the first of `cwds` that has one, then of the folders above them.

    Claude Code names the folder after the directory a session was LAUNCHED in, which can be above
    the one being worked in. The search up stops before the home folder: a session started there can
    be huge and about other work, and every project under it would take it as its own. A folder in
    `cwds` is always looked in, the home folder included. With nothing found, the answer is None."""
    for folder in [*cwds, *(a for cwd in cwds for a in _parents_below_home(cwd))]:
        for name in project_dir_names(folder):
            if newest := newest_transcript(projects / name, folder):
                return newest
    return None
