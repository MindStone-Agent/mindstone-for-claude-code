"""How this install's hook commands are written in settings.json, and which ones there are its own.

bootstrap.sh and `synapse setup` both use this, so they write one spelling and recognize the same
entries. bootstrap.sh runs it as a script:

    hook_commands.py fragment <orchestrator dir>       settings.fragment.json on stdin, filled in
    hook_commands.py ours <orchestrator dir> <settings.json>   a JSON list for merge-settings.jq
"""
from __future__ import annotations

import functools
import json
import os
import re
import sys
from pathlib import Path

_PLAIN = re.compile(r"[A-Za-z0-9_./:@%+,-]*")


def shell_path(folder: str, rest: str = "") -> str:
    """folder + rest as one word of a hook command. Claude Code runs hooks in a POSIX shell, on
    Windows too (Git Bash), where C:/Users is also /c/Users. A path the shell would split or change
    is quoted, with what the shell still expands inside double quotes escaped. In that form Windows
    keeps C:/: Git Bash doesn't convert a /c/... argument that holds an apostrophe."""
    if not _PLAIN.fullmatch(folder):
        return '"' + re.sub(r'([\\"$`])', r"\\\1", folder) + rest + '"'
    if re.match(r"[A-Za-z]:/", folder):
        folder = f"/{folder[0].lower()}{folder[2:]}"
    return folder + rest


def fill_fragment(text: str, folder: str) -> str:
    """The fragment's JSON text with each $ORCHESTRATOR_DIR/... path written by shell_path."""
    return re.sub(r"\$ORCHESTRATOR_DIR(/[A-Za-z0-9_./-]*)",
                  lambda m: json.dumps(shell_path(folder, m[1]), ensure_ascii=False)[1:-1], text)


@functools.lru_cache(maxsize=None)
def _is_folder(written: str, folder: str) -> bool:
    """Whether `written`, as it stands in a command, names `folder`: through a link, in other letter
    case where the volume ignores it, or in another spelling (/c/proj, C:/proj, C:\\proj)."""
    for path in (written, re.sub(r'\\([\\"$`])', r"\1", written)):
        if os.name == "nt":
            path = re.sub(r"^/([A-Za-z])(?=/)", r"\1:", path)
        try:
            if os.path.samefile(path, folder):
                return True
        except (OSError, ValueError):
            pass
    return False


def our_prefixes(command: str, folder: str) -> set[str]:
    """Each "<this folder>/hooks/" or "<this folder>/fleet/" in a command, exactly as written there.
    An entry with none isn't ours, even when it runs our Python on the user's own script."""
    found = set()
    for part in re.finditer(r"[/\\](?:hooks|fleet)[/\\]", command):
        before = command[:part.start()]
        for start in re.finditer(r"""(?:^|(?<=[\s"'=]))(?:[A-Za-z]:)?[/\\]""", before):
            if _is_folder(before[start.start():], folder):
                found.add(before[start.start():] + part[0])
    return found


def _commands(node: object) -> list[str]:
    if isinstance(node, dict):
        own = [node["command"]] if isinstance(node.get("command"), str) else []
        return own + [c for v in node.values() for c in _commands(v)]
    return [c for v in node for c in _commands(v)] if isinstance(node, list) else []


def _not_json(word: str) -> None:
    raise ValueError(f"{word} is not JSON")  # Python reads NaN and Infinity; jq saves them as null and 1.797e308


def ours_in(settings: Path, folder: str) -> list[str]:
    """Each hook command in a settings file that is ours, exactly as written there. Stops when the
    file isn't UTF-8 (jq would replace each character it can't read, and save that over the user's
    text) or isn't one JSON object (jq accepts nothing at all, or several documents)."""
    try:
        data = json.loads(settings.read_text(encoding="utf-8-sig"), parse_constant=_not_json)
    except UnicodeDecodeError:
        sys.exit(f"  ERROR: {settings} is not UTF-8 text (it may be saved as Windows-1252 or UTF-16), and it was "
                 "left as it is. Save it as UTF-8, then re-run.")
    except ValueError:
        data = []
    if data is not None and not isinstance(data, dict):
        sys.exit(f"  ERROR: {settings} does not hold one settings object. It was left as it is. Fix it, then re-run.")
    hooks = (data or {}).get("hooks")
    return sorted({c for c in _commands(hooks) if our_prefixes(c, folder)})


if __name__ == "__main__":
    for _stream in (sys.stdin, sys.stdout, sys.stderr):
        _stream.reconfigure(encoding="utf-8", errors="surrogateescape", newline="\n")
    if sys.argv[1] == "fragment":
        sys.stdout.write(fill_fragment(sys.stdin.read(), sys.argv[2]))
    else:
        print(json.dumps(ours_in(Path(sys.argv[3]), sys.argv[2])))
