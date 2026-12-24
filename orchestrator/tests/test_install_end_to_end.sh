#!/bin/bash
# test_install_end_to_end.sh: install MS4CC twice into a throwaway project and home folder, then run
# every installed hook the way Claude Code does. macOS, Linux and Git Bash on Windows.
# Needs git, jq, Python 3.10+ and a network connection (bootstrap installs two packages).
#   ./orchestrator/tests/test_install_end_to_end.sh ["my.app v2"]

set -u
REPO="$(cd "$(dirname "$0")/../.." && pwd)"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
TMP="$(cd "$TMP" && pwd -P)"
P="$TMP/${1:-my.app_v2}"  # Claude Code turns the dot, the underscore and a space into "-" too
export HOME="$TMP/home" EMBEDDER_BASE_URL="http://127.0.0.1:9/v1"  # no embedder: nothing leaves this test
unset CLAUDE_CONFIG_DIR CLAUDE_CODE_SESSION_ID CLAUDE_PROJECT_DIR PYTHONUTF8 PYTHONIOENCODING MSYS
command -v cygpath >/dev/null 2>&1 && export USERPROFILE="$(cygpath -w "$HOME")"
mkdir -p "$HOME" "$P"

pass=0; fail=0
check() { if [[ "$2" == "$3" ]]; then echo "  ok   - $1"; pass=$((pass+1)); else echo "  FAIL - $1 (got '$2', want '$3')"; fail=$((fail+1)); fi; }

for run in first second; do
  bash "$REPO/install.sh" --source "$REPO" --project "$P" > "$TMP/$run.log" 2>&1
  code=$?
  check "the $run install succeeds" "$code" 0
  [[ "$code" == 0 ]] || tail -30 "$TMP/$run.log"
done

PY="$P/orchestrator/.venv/bin/python"
"$PY" -c 'import sys' >/dev/null 2>&1; check ".venv/bin/python runs" "$?" 0

echo "a memory" > "$P/orchestrator/memory/probe.md"
check "Claude Code's memory folder is the real one, not a copy" "$(cat "$HOME"/.claude/projects/*-my-app-v2/memory/probe.md 2>/dev/null)" "a memory"
check "every slash command is there" "$(cd "$HOME/.claude/commands" && cat *.md | cksum)" "$(cd "$REPO/.claude/commands" && cat *.md | cksum)"

# In Claude Code hooks run through a POSIX shell, on Windows too (Git Bash).
"$PY" - "$HOME/.claude/settings.json" "$P" "$BASH" <<'PY'
import collections, json, os, subprocess, sys
from pathlib import Path
settings, project, bash = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
if os.name == "nt":
    bash = subprocess.run(["cygpath", "-w", bash], capture_output=True, text=True, encoding="utf-8").stdout.strip()
transcript = settings.parent / "projects" / "-t" / "s1.jsonl"
transcript.parent.mkdir(parents=True)
transcript.write_text('{"type":"user","message":{"role":"user","content":"hi"}}\n', encoding="utf-8", newline="\n")
hooks = [(event, h["command"]) for event, groups in json.loads(settings.read_text(encoding="utf-8"))["hooks"].items()
         for group in groups for h in group["hooks"]]
twice = [k for k, n in collections.Counter(hooks).items() if n > 1]
bad = [f"registered twice: {k}" for k in twice]
seen = set()
for event, command in hooks:
    kind = (event, command.split(" --")[0])  # one page of each paged hook is enough here
    if kind in seen:
        continue
    seen.add(kind)
    payload = {"session_id": "s1", "hook_event_name": event, "cwd": project, "transcript_path": str(transcript),
               "prompt": "hi \u2014 \U0001f427", "tool_name": "Bash", "source": "startup"}
    r = subprocess.run([bash, "-c", command], input=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                       capture_output=True, timeout=90)
    if r.returncode or b"Traceback" in r.stderr or b"Error" in r.stderr:
        bad.append(f"{event}: {command}\n    exit {r.returncode}: {r.stderr.decode('utf-8', 'replace')[-600:]}")
print("\n".join(bad) if bad else f"  {len(seen)} kinds of hook ran, {len(hooks)} registered")
sys.exit(bool(bad))
PY
check "every hook is registered once and runs" "$?" 0

echo; echo "passed: $pass   failed: $fail"
[[ "$fail" == 0 ]]
