#!/bin/bash
# test_bootstrap.sh: what bootstrap.sh does to a user's own files and settings, on macOS, Linux and
# Git Bash. No network: uv is a stub and .venv holds a python that ignores pip. Needs jq, and a
# python (3.10+) on PATH that has openai and sqlite-vec.
#   ./orchestrator/tests/test_bootstrap.sh

set -u
REPO="$(cd "$(dirname "$0")/../.." && pwd)"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
TMP="$(cd "$TMP" && pwd -P)"
unset CLAUDE_CONFIG_DIR PYTHONPATH MSYS
WINDOWS=false; BIN=bin
case "$(uname -s)" in MINGW*|MSYS*|CYGWIN*) WINDOWS=true; BIN=Scripts ;; esac
REAL="$(command -v python || command -v python3)"

pass=0; fail=0
check() { if [[ "$2" == "$3" ]]; then echo "  ok   - $1"; pass=$((pass+1)); else echo "  FAIL - $1 (got '$2', want '$3')"; fail=$((fail+1)); fi; }

mkdir -p "$TMP/stubs" "$TMP/nolinks"
printf '#!/bin/bash\nexit 0\n' > "$TMP/stubs/uv"
printf '#!/bin/bash\nexit 1\n' > "$TMP/nolinks/ln"  # Windows without Developer Mode
chmod +x "$TMP/stubs/uv" "$TMP/nolinks/ln"
export PATH="$TMP/stubs:$PATH"

# project <dir>: a project with the engine in it and a stand-in venv.
project() {
  mkdir -p "$1/orchestrator/.venv/$BIN" "$1/.claude/commands"
  cp "$REPO"/.claude/commands/{checkpoint,synapse-post}.md "$1/.claude/commands/"
  local d
  for d in hooks fleet lib bootstrap.sh settings.fragment.json; do cp -R "$REPO/orchestrator/$d" "$1/orchestrator/$d"; done
  printf '#!/bin/bash\n[[ "${1:-} ${2:-}" == "-m pip" ]] && exit 0\nexec "%s" "$@"\n' "$REAL" > "$1/orchestrator/.venv/$BIN/python"
  chmod +x "$1/orchestrator/.venv/$BIN/python"
}
# home <dir>: use it as the home folder.
home() { mkdir -p "$1"; export HOME="$1"; if $WINDOWS; then export USERPROFILE="$(cygpath -w "$1")"; fi; }
run() { bash "$1/orchestrator/bootstrap.sh" > "$TMP/log" 2>&1; local code=$?; [[ $code == 0 ]] || sed 's/^/      | /' "$TMP/log" | tail -8; return $code; }
hooks() { jq '[.hooks[][].hooks[]] | length' < "$1" | tr -d '\r'; }
# hook_runs <settings> <script>: "0 " when the shell can run the first Stop hook that names it.
hook_runs() {
  local cmd; cmd="$(jq -r --arg s "$2" '[.hooks.Stop[].hooks[].command | select(contains($s))][0] // empty' < "$1" | tr -d '\r')"
  [[ -n "$cmd" ]] || { echo "no such hook"; return; }
  echo '{}' | bash -c "$cmd" >/dev/null 2>"$TMP/err"
  echo "$? $(cat "$TMP/err")"
}
# dirlink <target> <link>: a link to a folder, without the rights a Windows symlink needs.
dirlink() {
  if $WINDOWS; then "$REAL" -c 'import _winapi, sys; _winapi.CreateJunction(*sys.argv[1:])' "$(cygpath -m "$1")" "$(cygpath -m "$2")"
  else ln -s "$1" "$2"; fi
}
WANT=$(hooks "$REPO/orchestrator/settings.fragment.json")

echo "== the user's own command file survives every update =="
for links in allowed refused; do
  if [[ $links == refused ]]; then $WINDOWS || continue; export PATH="$TMP/nolinks:$PATH"; fi
  P="$TMP/own-$links"; project "$P"; home "$TMP/home-$links"; C="$HOME/.claude/commands"
  mkdir -p "$C"; echo "USER OWN" > "$C/checkpoint.md"
  for v in 1 2 3; do
    echo "release $v" > "$P/.claude/commands/checkpoint.md"
    run "$P"; check "links $links: run $v succeeds" "$?" 0
    check "links $links: run $v installs release $v" "$(cat "$C/checkpoint.md")" "release $v"
  done
  check "links $links: the user's file is still there, once" "$(cat "$C"/checkpoint.md.backup* | grep -c "USER OWN")" 1
  check "links $links: our own old copies are not kept as backups" "$(ls "$C"/checkpoint.md.backup* | wc -l | tr -d ' ')" 1
done
PATH="${PATH#"$TMP/nolinks:"}"

echo "== the config folder is the project's own .claude =="
P="$TMP/same"; project "$P"; home "$TMP/home-same"
export CLAUDE_CONFIG_DIR="$P/.claude"
run "$P"; check "it succeeds" "$?" 0
unset CLAUDE_CONFIG_DIR
check "the commands are untouched" "$(cd "$P/.claude/commands" && ls -A | tr '\n' ' '; cksum < "$P/.claude/commands/checkpoint.md")" \
  "checkpoint.md synapse-post.md $(cksum < "$REPO/.claude/commands/checkpoint.md")"
check "the hooks are installed there" "$(hooks "$P/.claude/settings.json")" "$WANT"

echo "== settings =="
P="$TMP/John O'Neil & co"; project "$P"; home "$TMP/home-space"; S="$HOME/.claude/settings.json"
run "$P" && run "$P"; check "a path with a space, an apostrophe and & installs twice" "$?" 0
check "and each hook is there once" "$(hooks "$S")" "$WANT"
check "and the shell can run them" "$(hook_runs "$S" report.py)" "0 "
echo '{ not json' > "$S"
bash "$P/orchestrator/bootstrap.sh" >/dev/null 2>&1; check "settings that don't parse stop it" "$([[ $? != 0 ]] && echo stopped)" "stopped"
check "and are left as they were" "$(cat "$S")" "{ not json"
: > "$S"; run "$P"; check "an empty settings file gets the hooks" "$? $(hooks "$S")" "0 $WANT"

echo "== the memory folder =="
M="$(ls -d "$HOME"/.claude/projects/*/memory)"
echo "a memory" > "$M/probe.md"
check "what Claude Code writes lands in the project" "$(cat "$P/orchestrator/memory/probe.md" 2>/dev/null)" "a memory"

echo "== letters outside ASCII in the project, home and temp folders =="
P="$TMP/José/app"; project "$P"; home "$TMP/José"; mkdir -p "$TMP/José/tmp"
TMPDIR="$TMP/José/tmp" run "$P" && TMPDIR="$TMP/José/tmp" run "$P"; check "it installs twice" "$?" 0
check "each hook is there once" "$(hooks "$HOME/.claude/settings.json")" "$WANT"
check "and the shell can run them" "$(hook_runs "$HOME/.claude/settings.json" report.py)" "0 "

echo "== characters Git Bash doesn't convert, in the home folder =="
P="$TMP/plain"; project "$P"; home "$TMP/O'Neil [1];x"; S="$HOME/.claude/settings.json"; mkdir -p "$HOME/.claude"
echo '{"hooks": {"Stop": [{"matcher": "*", "hooks": [{"type": "command", "command": "mine"}]}]}}' > "$S"
run "$P"; check "the hooks are merged into the user's settings" "$? $(hooks "$S")" "0 $((WANT + 1))"

echo "== a path the shell would expand, with Fleet on =="
P="$TMP/x\$y\`id\`"; project "$P"; home "$TMP/home-expand"; S="$HOME/.claude/settings.json"; mkdir -p "$HOME/.claude" "$P/orchestrator/config"
echo '{"statusLine": {"type": "command", "command": "my-bar"}}' > "$S"
fleet() { printf '[synapse]\nbase_url = "http://127.0.0.1:9"\nhandle = "x"\n[fleet]\nenabled = %s\n' "$1" > "$P/orchestrator/config/synapse.toml"; }
if "$REAL" -c 'import tomllib' 2>/dev/null; then
  fleet true; export MS4CC_FLEET_INLINE=1  # Fleet can be on in Windows too, for this test
  run "$P"; first="$(jq -r .statusLine.command < "$S")"
  check "the user's status line is wrapped" "$([[ "$first" == *statusline.py*" --wrap-b64 "* ]] && echo wrapped)" "wrapped"
  run "$P"; check "a re-run doesn't wrap our own status line" "$(jq -r .statusLine.command < "$S")" "$first"
  unset MS4CC_FLEET_INLINE; fleet false
else echo "  skip - the status line (Fleet needs Python 3.11)"; fi
run "$P"; check "with Fleet off the user's status line is back" "$(jq -r .statusLine.command < "$S" | tr -d '\r')" "my-bar"
check "each hook is there once" "$(hooks "$S")" "$WANT"
check "and the shell can run them" "$(hook_runs "$S" report.py)" "0 "

echo "== the same project under another name =="
P="$TMP/Names"; project "$P"; home "$TMP/home-names"; S="$HOME/.claude/settings.json"; dirlink "$P" "$TMP/link"
run "$P" && run "$TMP/link"; check "through a link, each hook is there once" "$? $(hooks "$S")" "0 $WANT"
if [[ "$TMP/names" -ef "$P" ]]; then
  run "$TMP/names"; check "in other letter case, each hook is there once" "$? $(hooks "$S")" "0 $WANT"
else echo "  skip - other letter case (this volume tells it apart)"; fi

echo "== the user's own hooks that look like ours =="
P="$TMP/mine"; project "$P"; home "$TMP/home-mine"; S="$HOME/.claude/settings.json"; run "$P"
O="$(cd "$P/orchestrator" && pwd)"
mine="$(printf '%s\n' "$O/.venv/bin/python /home/me/own.py" "/usr/bin/env python3 /x$O/hooks/own.py")"
MSYS2_ARG_CONV_EXCL='*' jq --arg c "$mine" '.hooks.Stop += [{matcher: "*", hooks: ($c | split("\n") | map({type: "command", command: .}))}]' \
  < "$S" > "$TMP/s.json" && cp "$TMP/s.json" "$S"
run "$P"; check "our Python on their script, and a longer path that ends like ours, are kept" \
  "$? $(hooks "$S") $(jq -r '.hooks.Stop[].hooks[].command' < "$S" | tr -d '\r' | grep -c '/own\.py$')" "0 $((WANT + 2)) 2"

echo "== the user's own identity file =="
P="$TMP/own-id"; project "$P"; echo project > "$P/orchestrator/IDENTITY.md"; home "$TMP/home-id"; C="$HOME/.claude"
mkdir -p "$C"; echo mine > "$C/IDENTITY.md"
PATH="$TMP/nolinks:$PATH" bash "$P/orchestrator/bootstrap.sh" >/dev/null 2>&1  # stops here on macOS and Linux
check "links refused: it stays where it is" "$(cat "$C/IDENTITY.md" 2>&1) $(ls "$C" | grep -c IDENTITY)" "mine 1"
if ! $WINDOWS || MSYS=winsymlinks:nativestrict ln -s "$P/orchestrator/IDENTITY.md" "$TMP/probe" 2>/dev/null; then
  run "$P"; check "links allowed: it is replaced and backed up" "$? $(cat "$C/IDENTITY.md" "$C/IDENTITY.md.backup" | tr '\n' ' ')$(ls "$C" | grep -c IDENTITY)" "0 project mine 2"
else echo "  skip - links allowed (this Windows refuses file links)"; fi

echo "== settings that aren't UTF-8 =="
S="$C/settings.json"; rm -f "$S"*; printf '{"env": {"NAME": "Jos\351"}}' > "$S"; before="$(cksum < "$S")"
bash "$P/orchestrator/bootstrap.sh" > "$TMP/log" 2>&1; check "it stops, and the file is as it was" "$([[ $? != 0 ]] && echo stopped) $(cksum < "$S")" "stopped $before"
check "and names the file and the reason" "$(grep -c "settings.json is not UTF-8" "$TMP/log")" 1

echo "== settings that aren't one object =="
for text in $' \n\t\n' '{"model": "opus"} {"model": "sonnet"}' '["a"]' '{"model": ' '{"n": .5}' '{"n": NaN}'; do
  rm -f "$S"*; printf '%s' "$text" > "$S"; before="$(cksum < "$S")"
  bash "$P/orchestrator/bootstrap.sh" > "$TMP/log" 2>&1
  check "it stops, says so, and leaves the file: ${text:0:12}" \
    "$([[ $? != 0 ]] && echo stopped) $(grep -c "does not hold one settings object" "$TMP/log") $(cksum < "$S")" "stopped 1 $before"
done
printf 'null' > "$S"; run "$P"; check "null counts as no settings" "$? $(hooks "$S")" "0 $WANT"

if $WINDOWS; then
  echo "== Windows =="
  P="$TMP/realbin"; project "$P"; home "$TMP/home-realbin"; cp -R "$P/orchestrator/.venv/Scripts" "$P/orchestrator/.venv/bin"
  run "$P"; check "a .venv/bin folder that isn't a link is moved aside" "$? $([[ -d "$P/orchestrator/.venv/bin.backup" && "$P/orchestrator/.venv/bin" -ef "$P/orchestrator/.venv/Scripts" ]] && echo linked)" "0 linked"
  P="$TMP/leftover"; mkdir -p "$P/orchestrator/hooks.old"; echo x > "$P/orchestrator/hooks.old/f"
  "$REAL" -c 'import sys, time; f = open(sys.argv[1]); print("open", flush=True); time.sleep(120)' "$(cygpath -m "$P/orchestrator/hooks.old/f")" > "$TMP/held" & holder=$!
  until [[ -s "$TMP/held" ]]; do sleep 1; done
  bash "$REPO/install.sh" --source "$REPO" --project "$P" --no-bootstrap > "$TMP/log" 2>&1
  check "an old engine folder still in use doesn't stop the next install" "$? $([[ -f "$P/orchestrator/hooks/session_start.py" ]] && echo installed)" "0 installed"
  kill "$holder" 2>/dev/null; wait "$holder" 2>/dev/null
  P="$TMP/John O'Neil & co"
  mv "$P" "$TMP/moved"; run "$TMP/moved"; check "a moved project bootstraps again" "$?" 0
  [[ "$TMP/moved/orchestrator/.venv/bin" -ef "$TMP/moved/orchestrator/.venv/Scripts" ]]; check "and .venv/bin is its own" "$?" 0
  P="$TMP/spell"; project "$P"
  for form in -m -w; do
    home "$TMP/home$form"; mkdir -p "$HOME/.claude"; O="$(cygpath $form "$P/orchestrator")"
    MSYS2_ARG_CONV_EXCL='*' jq -n --arg o "$O" '{hooks: {Stop: [{matcher: "*", hooks: [
      {type: "command", command: ($o + "/.venv/bin/python " + $o + "/hooks/session_end.py")}, {type: "command", command: "mine"}]}]}}' \
      > "$HOME/.claude/settings.json"
    run "$P"; check "hooks written as $O are replaced, others kept" "$? $(hooks "$HOME/.claude/settings.json")" "0 $((WANT + 1))"
  done
  home "$TMP/profile"; mkdir -p "$TMP/network-home"
  HOME="$TMP/network-home" run "$P"; check "with HOME elsewhere it still installs where Claude Code looks" \
    "$? $(hooks "$TMP/profile/.claude/settings.json")" "0 $WANT"
fi

echo; echo "passed: $pass   failed: $fail"
[[ "$fail" == 0 ]]
