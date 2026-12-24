#!/bin/bash
# bootstrap.sh — Resurrect the active orchestrator on a machine.
#
# Idempotent. Safe to run multiple times.
#
# Steps:
#   1. Create/update Python virtualenv at orchestrator/.venv (uv preferred, pip fallback)
#   2. Install dependencies from pyproject.toml
#   3. Symlink identity files to ~/.claude/ (IDENTITY.md, USER.md, LOG.md)
#   4. Symlink memory directory so Claude Code auto-loads project memories
#   5. Merge hook registrations into ~/.claude/settings.json
#   6. Backfill the vector store from all current memory files (first run only)
#
# Run from anywhere:
#   ./orchestrator/bootstrap.sh
#   or
#   bash /path/to/your/project/orchestrator/bootstrap.sh
#
# Normally you don't run this directly — install.sh (at the MS4CC repo root)
# fetches the framework and then calls this to wire it up.

set -e

ORCHESTRATOR_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_DIR="$(dirname "$ORCHESTRATOR_DIR")"
CLAUDE_DIR="${CLAUDE_CONFIG_DIR:-$HOME/.claude}"
VENV_DIR="$ORCHESTRATOR_DIR/.venv"
DB_PATH="$ORCHESTRATOR_DIR/vectors.db"

# Git Bash on Windows. There `ln -s` makes a COPY unless told otherwise, and a copied memory folder
# would silently split from the real one: ask for real links, and handle a refusal below.
WINDOWS=false
case "$(uname -s)" in
  MINGW*|MSYS*|CYGWIN*)
    WINDOWS=true
    export MSYS="${MSYS:+$MSYS }winsymlinks:nativestrict" CYGWIN="${CYGWIN:+$CYGWIN }winsymlinks:nativestrict"
    # Claude Code finds its folder from USERPROFILE; HOME can be a network drive on a work machine.
    CLAUDE_DIR="$(cygpath -u "${CLAUDE_CONFIG_DIR:-$USERPROFILE/.claude}")"
    ;;
esac

# python3, or python where it has no such name. Run it to be sure: on Windows, python3 is often a
# shortcut to the Microsoft Store that exists on PATH and does nothing.
PYTHON=""
for candidate in python3 python; do
  if "$candidate" -c 'import sys; sys.exit(sys.version_info < (3, 10))' >/dev/null 2>&1; then
    PYTHON="$candidate"
    break
  fi
done

# jq, in the folder that holds the merge's own files: jq on Windows can't open a filter or a slurped
# file whose path has a letter like é, so those are named relative to it and settings.json comes on
# stdin. Git Bash would also rewrite the text of a /c/... argument to C:/..., and jq ends its lines
# with CRLF there. A failed jq still fails here (pipefail), before anything is moved.
run_jq() {
  if $WINDOWS; then
    (set -o pipefail; cd "$MERGE_DIR" && MSYS2_ARG_CONV_EXCL='*' jq "$@" | tr -d '\r')
  else
    (cd "$MERGE_DIR" && jq "$@")
  fi
}

# A path as a Windows program needs it. (Git Bash converts most arguments by itself, but not one
# that holds an apostrophe, for example.)
native() {
  if $WINDOWS; then cygpath -m "$1"; else printf '%s' "$1"; fi
}

# Move a file out of the way without losing an earlier backup.
backup() {
  local to="$1.backup"
  if [[ -e "$to" || -L "$to" ]]; then to="$1.backup.$(date +%s).$$"; fi
  mv "$1" "$to"
}

# A folder link. A Windows junction needs no special rights; a symlink there does.
link_dir() {
  if $WINDOWS; then
    "$VENV_DIR/bin/python" -c 'import _winapi, sys; _winapi.CreateJunction(sys.argv[1], sys.argv[2])' "$(native "$1")" "$(native "$2")"
  else
    ln -s "$1" "$2"
  fi
}

# Every command, hook and doc runs .venv/bin/python; a Windows venv has .venv/Scripts instead. A
# junction holds a full path, so one made before the project was moved is made again.
link_venv_bin() {
  if $WINDOWS && [[ -d "$VENV_DIR/Scripts" && ! "$VENV_DIR/bin" -ef "$VENV_DIR/Scripts" ]]; then
    if [[ -L "$VENV_DIR/bin" ]]; then
      rm "$VENV_DIR/bin"
    elif [[ -e "$VENV_DIR/bin" ]]; then
      echo "  WARN: $VENV_DIR/bin is a folder of its own, not a link to Scripts: moving it to a .backup"
      backup "$VENV_DIR/bin"
    fi
    "$VENV_DIR/Scripts/python" -c 'import _winapi, sys; _winapi.CreateJunction(sys.argv[1], sys.argv[2])' \
      "$(native "$VENV_DIR/Scripts")" "$(native "$VENV_DIR/bin")"
  fi
}

echo "MindStone for Claude Code — bootstrap"
echo "====================================="
echo "Orchestrator dir: $ORCHESTRATOR_DIR"
echo "Project dir:      $PROJECT_DIR"
echo "Claude Code dir:  $CLAUDE_DIR"
echo ""

mkdir -p "$CLAUDE_DIR"

# ---------------------------------------------------------------------------
# 1 + 2. Create/refresh venv and install dependencies
# ---------------------------------------------------------------------------

echo "[1/5] Python virtualenv at $VENV_DIR..."
if [[ -d "$VENV_DIR" ]]; then
  echo "  OK: venv already exists"
fi

if ! command -v uv >/dev/null 2>&1 && [[ -z "$PYTHON" && ! -d "$VENV_DIR" ]]; then
  echo "  ERROR: no working Python 3.10 or newer on PATH. Install it from python.org, then re-run."
  exit 1
fi

if command -v uv >/dev/null 2>&1; then
  echo "  Using uv"
  (cd "$ORCHESTRATOR_DIR" && uv sync --quiet) || {
    echo "  WARN: uv sync failed; falling back to pip"
    if [[ -z "$PYTHON" ]]; then echo "  ERROR: no working Python 3.10 or newer on PATH."; exit 1; fi
    "$PYTHON" -m venv "$VENV_DIR"
    link_venv_bin
    "$VENV_DIR/bin/python" -m pip install --quiet -e "$ORCHESTRATOR_DIR"
  }
else
  echo "  uv not found; using stdlib venv + pip"
  if [[ ! -d "$VENV_DIR" ]]; then
    "$PYTHON" -m venv "$VENV_DIR"
  fi
  link_venv_bin
  "$VENV_DIR/bin/python" -m pip install --quiet --upgrade pip
  "$VENV_DIR/bin/python" -m pip install --quiet -e "$ORCHESTRATOR_DIR"
fi
link_venv_bin

# Verify critical imports
"$VENV_DIR/bin/python" -c "import openai, sqlite_vec" || {
  echo "  ERROR: Dependencies failed to install. Check $VENV_DIR."
  exit 1
}
echo "  OK: openai + sqlite-vec installed in venv"
echo ""

# ---------------------------------------------------------------------------
# 3. Symlink identity files to ~/.claude/
# ---------------------------------------------------------------------------

echo "[2/5] Symlinking identity files..."
for f in IDENTITY.md USER.md LOG.md; do
  target="$ORCHESTRATOR_DIR/$f"
  link="$CLAUDE_DIR/$f"

  if [[ ! -f "$target" ]]; then
    echo "  SKIP: $target does not exist yet (first-run onboarding will create it)"
    continue
  fi

  if [[ -L "$link" && "$(readlink "$link")" == "$target" ]]; then
    echo "  OK:   $link → $target (already correct)"
    continue
  fi

  # Make the new link first, so what is there now is only moved when something can take its place.
  new_link="$link.new.$$"
  if ! ln -s "$target" "$new_link" 2>/dev/null; then
    if ! $WINDOWS; then
      echo "  ERROR: could not link $link → $target"
      exit 1
    fi
    echo "  SKIP: $link not linked (Windows needs Developer Mode for file links). The hooks read $target directly."
    continue
  fi

  if [[ -L "$link" ]]; then
    echo "  REPLACE: $link was → $(readlink "$link")"
    rm "$link"
  elif [[ -e "$link" ]]; then
    echo "  WARN: $link exists and is not a symlink — moving it to a .backup file"
    backup "$link"
  fi

  mv "$new_link" "$link"
  echo "  LINK: $link → $target"
done
echo ""

# ---------------------------------------------------------------------------
# 4. Symlink memory dir so Claude Code auto-loads memories
# ---------------------------------------------------------------------------

echo "[3/5] Symlinking memory directory + slash commands..."
# Claude Code's own folder name: every character that isn't a letter or digit becomes "-".
ESCAPED_PATH=$("$VENV_DIR/bin/python" -c 'import sys; sys.path.insert(0, sys.argv[1])
from claude_dirs import cc_sanitize; sys.stdout.write(cc_sanitize(sys.argv[2]))' "$(native "$ORCHESTRATOR_DIR/hooks")" "$(native "$PROJECT_DIR")")
MEM_LINK="$CLAUDE_DIR/projects/${ESCAPED_PATH}/memory"
MEM_TARGET="$ORCHESTRATOR_DIR/memory"

mkdir -p "$(dirname "$MEM_LINK")" "$MEM_TARGET"

if [[ -L "$MEM_LINK" ]]; then
  existing=$(readlink "$MEM_LINK")
  if [[ "$existing" == "$MEM_TARGET" ]]; then
    echo "  OK: $MEM_LINK → $MEM_TARGET (already correct)"
  else
    echo "  REPLACE: $MEM_LINK was → $existing"
    rm "$MEM_LINK"
    link_dir "$MEM_TARGET" "$MEM_LINK"
    echo "  LINK: $MEM_LINK → $MEM_TARGET"
  fi
elif [[ -e "$MEM_LINK" ]]; then
  echo "  WARN: $MEM_LINK exists and is not a symlink. Manual migration required."
else
  link_dir "$MEM_TARGET" "$MEM_LINK"
  echo "  LINK: $MEM_LINK → $MEM_TARGET"
fi

# Slash commands: symlink the project's .claude/commands/*.md into ~/.claude/commands/
# so they are available no matter which directory Claude Code is launched from. A
# $HOME launch reads ~/.claude/commands (user scope), NOT the project's project-scope
# commands dir — without this, an operator who doesn't cd into the project before
# launching gets zero commands. The project/repo stays the single source of truth;
# re-running bootstrap (or a git pull on a direct checkout) keeps the symlinks current.
CMD_SRC_DIR="$PROJECT_DIR/.claude/commands"
CMD_LINK_DIR="$CLAUDE_DIR/commands"
if [[ "$CMD_SRC_DIR" -ef "$CMD_LINK_DIR" ]]; then
  echo "  OK: $CMD_LINK_DIR is the project's own commands folder"
elif [[ -d "$CMD_SRC_DIR" ]] && compgen -G "$CMD_SRC_DIR/*.md" >/dev/null; then
  mkdir -p "$CMD_LINK_DIR"
  linked=0
  copied=0
  # Where Windows refuses links, what we copied (checksum and name), so the next run can tell our
  # own older copy, which it replaces, from the user's file, which it keeps as a backup.
  copies="$CMD_LINK_DIR/.ms4cc-copied"
  copies_new=""
  for cmd in "$CMD_SRC_DIR"/*.md; do
    link="$CMD_LINK_DIR/$(basename "$cmd")"
    if [[ -L "$link" ]]; then
      if [[ "$(readlink "$link")" == "$cmd" ]]; then linked=$((linked+1)); continue; fi
      rm "$link"
    elif [[ -e "$link" ]]; then
      if $WINDOWS && { cmp -s "$cmd" "$link" || grep -qxF "$(cksum < "$link") $(basename "$cmd")" "$copies" 2>/dev/null; }; then
        rm "$link"
      else
        backup "$link"
      fi
    fi
    if ln -s "$cmd" "$link" 2>/dev/null; then
      linked=$((linked+1))
    elif $WINDOWS; then
      cp "$cmd" "$link"
      copied=$((copied+1))
      copies_new+="$(cksum < "$cmd") $(basename "$cmd")"$'\n'
    else
      echo "  ERROR: could not link $link → $cmd"
      exit 1
    fi
  done
  if [[ -n "$copies_new" ]]; then printf '%s' "$copies_new" > "$copies"; else rm -f "$copies"; fi
  if [[ "$copied" -gt 0 ]]; then
    echo "  COPY: $copied commands (Windows needs Developer Mode for file links). Re-run bootstrap after an update."
  fi
  echo "  LINK: $CMD_LINK_DIR/*.md → $CMD_SRC_DIR/ ($linked commands)"
fi
echo ""

# ---------------------------------------------------------------------------
# 5. Merge settings fragment into ~/.claude/settings.json
# ---------------------------------------------------------------------------

echo "[4/5] Merging settings fragment..."
SETTINGS_FILE="$CLAUDE_DIR/settings.json"
FRAGMENT_FILE="$ORCHESTRATOR_DIR/settings.fragment.json"

if [[ ! -f "$FRAGMENT_FILE" ]]; then
  echo "  SKIP: settings.fragment.json not found at $FRAGMENT_FILE"
elif ! command -v jq >/dev/null 2>&1; then
  echo "  WARN: jq not installed. Install via: brew install jq (macOS) / apt-get install jq (Linux) / winget install jqlang.jq (Windows)"
  echo "        Then manually merge $FRAGMENT_FILE into $SETTINGS_FILE."
else
  MERGE_DIR=$(mktemp -d)
  trap 'rm -rf "$MERGE_DIR"' EXIT
  cp "$ORCHESTRATOR_DIR/lib/merge-settings.jq" "$MERGE_DIR/merge.jq"
  # lib/hook_commands.py decides how our paths are written, and which hooks in settings.json are ours.
  hook_commands() { "$VENV_DIR/bin/python" "$(native "$ORCHESTRATOR_DIR/lib/hook_commands.py")" "$@"; }
  hook_commands fragment "$(native "$ORCHESTRATOR_DIR")" < "$FRAGMENT_FILE" > "$MERGE_DIR/fragment.json"

  # Fleet's status line is installed only while [fleet] enabled = true in config/synapse.toml,
  # and the merge removes it again (restoring a wrapped status line) when Fleet is off. So
  # re-run bootstrap after turning Fleet on or off, and BEFORE rolling MS4CC back to a release
  # without Fleet: an older merge doesn't know to unwrap it.
  FLEET_ON=false
  fleet_state=$(cd "$ORCHESTRATOR_DIR" && "$VENV_DIR/bin/python" -c \
    'from fleet.common import bootstrap_state; print(bootstrap_state())' 2>/dev/null) || fleet_state=off
  if [[ "$fleet_state" == on* ]]; then
    if [[ "$ORCHESTRATOR_DIR" =~ [[:space:]] ]]; then
      echo "  WARN: Fleet is on, but $ORCHESTRATOR_DIR contains whitespace: the Fleet status line is not installed."
    else
      FLEET_ON=true
    fi
    if [[ "$fleet_state" == "on plain-http" ]]; then
      echo "  WARN: Fleet is on and synapse.toml's base_url is plain http:// to a remote host: your token is sent unencrypted."
    fi
  fi

  if [[ -s "$SETTINGS_FILE" ]]; then
    hook_commands ours "$(native "$ORCHESTRATOR_DIR")" "$(native "$SETTINGS_FILE")" > "$MERGE_DIR/ours.json"
    # jq accepts an empty stream or several documents, and would write back an empty or invalid file.
    if [[ "$(run_jq -n '[inputs] | length == 1 and (.[0] | type == "object" or . == null)' < "$SETTINGS_FILE" 2>/dev/null)" != true ]]; then
      echo "  ERROR: $SETTINGS_FILE does not hold one settings object. It was left as it is. Fix it, then re-run."
      exit 1
    fi
    cp "$SETTINGS_FILE" "${SETTINGS_FILE}.backup.$(date +%s)"
    sl_before=$(run_jq -c '.statusLine // null' < "$SETTINGS_FILE" 2>/dev/null || echo null)
    # Merge hooks PER-EVENT (orchestrator/lib/merge-settings.jq): re-add the
    # MS4CC-managed entries (a script under $ORCHESTRATOR_DIR, however it is spelled) fresh from the
    # fragment so re-runs stay idempotent and don't stack duplicates, while
    # PRESERVING any hook the operator added on top of the framework. The old
    # `.hooks = $frag[0].hooks` overwrite dropped those foreign hooks (#68).
    # Also set autoCompactEnabled from the fragment and deep-merge env (fragment
    # wins). autoCompactEnabled=true + CLAUDE_AUTOCOMPACT_PCT_OVERRIDE are part of
    # the MS4CC compaction-handoff design — harness auto-compact is the backstop,
    # PreCompact is the handoff floor. MS4CC (Claude Code) substrate only, NOT
    # MindStone-proper (its no-compaction rule does not apply). See docs/scri-38-cc-*.md.
    if ! run_jq --arg orch "$ORCHESTRATOR_DIR" --slurpfile ours ours.json --argjson fleet "$FLEET_ON" \
         --slurpfile frag fragment.json -f merge.jq < "$SETTINGS_FILE" > "${SETTINGS_FILE}.tmp"; then
      rm -f "${SETTINGS_FILE}.tmp"
      echo "  ERROR: could not merge the hooks into $SETTINGS_FILE. It was left as it is."
      exit 1
    fi
    mv "${SETTINGS_FILE}.tmp" "$SETTINGS_FILE"
    sl_after=$(run_jq -c '.statusLine // null' < "$SETTINGS_FILE" 2>/dev/null || echo null)
    if [[ "$sl_before" == "$sl_after" ]]; then sl_msg="status line unchanged"
    elif [[ "$sl_after" == */orchestrator/fleet/statusline.py*" --wrap-b64 "* ]]; then sl_msg="Fleet status line installed, wrapping yours"
    elif [[ "$sl_after" == */orchestrator/fleet/statusline.py* ]]; then sl_msg="Fleet status line installed"
    elif [[ "$sl_after" == "null" ]]; then sl_msg="Fleet status line removed"
    else sl_msg="your own status line restored"; fi
    echo "  MERGED: $FRAGMENT_FILE → $SETTINGS_FILE ($sl_msg)"
    echo "          (backup at ${SETTINGS_FILE}.backup.*)"
  else
    # Through the same merge, so the status line follows the Fleet setting here too.
    echo '{}' | run_jq --arg orch "$ORCHESTRATOR_DIR" --argjson fleet "$FLEET_ON" \
       --slurpfile frag fragment.json -f merge.jq > "$SETTINGS_FILE"
    echo "  CREATED: $SETTINGS_FILE from fragment"
  fi
fi
echo ""

# ---------------------------------------------------------------------------
# 6. First-run index backfill
# ---------------------------------------------------------------------------

echo "[5/5] Vector index..."
if [[ -f "$DB_PATH" ]]; then
  existing_count=$("$VENV_DIR/bin/python" -c "
import sys
sys.path.insert(0, sys.argv[1])
from vectorstore import VectorStore
from pathlib import Path
s = VectorStore(Path(sys.argv[2]))
s.init_schema()
print(s.count())
" "$(native "$ORCHESTRATOR_DIR/hooks")" "$(native "$DB_PATH")" 2>/dev/null || echo "0")
  echo "  OK: vectors.db exists with $existing_count chunks"
else
  if [[ -z "$(ls "$ORCHESTRATOR_DIR/memory"/*.md 2>/dev/null)" ]]; then
    echo "  SKIP: no memory files yet. Index will build on first /checkpoint."
  else
    # Preflight the CONFIGURED embedder before the initial index. The embedder is
    # LOCAL-FIRST (hooks/embedder.py: Ollama at 127.0.0.1:11434/v1, model
    # nomic-embed-text; EMBEDDER_BASE_URL / EMBEDDER_MODEL / EMBEDDER_API_KEY
    # override; OPENAI_API_KEY is consulted ONLY for openai.com endpoints). Probe
    # with a real 1-chunk embed — proves the endpoint is reachable AND the model is
    # pulled. A fresh default install needs Ollama + the embed model, NOT an OpenAI
    # key — the old gate here skipped silently whenever OPENAI_API_KEY was absent.
    if preflight=$(cd "$ORCHESTRATOR_DIR/hooks" && "$VENV_DIR/bin/python" - <<'PY' 2>&1
import sys
sys.path.insert(0, ".")
from embedder import Embedder
e = Embedder()
try:
    v = e.embed("bootstrap preflight")
    # embed() degrades to a ZERO VECTOR on failure (and warns on stderr) rather than
    # raising — so the truthful health signal is a non-zero vector, not "no exception".
    if not any(v):
        raise RuntimeError("embedder returned a zero vector (endpoint unreachable or model missing — see warning above)")
    print(f"{e.base_url} model={e.model}")
except Exception as exc:
    print(f"{e.base_url} model={e.model} :: {type(exc).__name__}: {exc}")
    sys.exit(1)
PY
    ); then
      echo "  Embedder reachable ($preflight). Building initial index (this may take a minute)..."
      (cd "$ORCHESTRATOR_DIR/hooks" && "$VENV_DIR/bin/python" indexer.py backfill) || {
        echo "  WARN: Initial indexing failed. The embedder preflight succeeded, so this is"
        echo "        likely a chunking/db issue, not credentials — inspect the output above,"
        echo "        then re-run: orchestrator/hooks/indexer.py backfill"
      }
    else
      echo "  ERROR: embedding endpoint NOT usable — initial index NOT built."
      echo "         $preflight"
      if [[ "$preflight" == *"127.0.0.1:11434"* ]]; then
        echo "         The default embedder is LOCAL Ollama — no OpenAI key is involved. Fix:"
        echo "           1) start Ollama (open the app, or run: ollama serve)"
        echo "           2) pull the embed model shown above:  ollama pull nomic-embed-text"
      elif [[ "$preflight" == *"openai.com"* ]]; then
        echo "         Cloud OpenAI endpoint configured — set OPENAI_API_KEY (or EMBEDDER_API_KEY)."
      else
        echo "         Check EMBEDDER_BASE_URL / EMBEDDER_MODEL / EMBEDDER_API_KEY."
      fi
      echo "         Then re-run orchestrator/bootstrap.sh — or run /checkpoint inside a session;"
      echo "         the index builds there too once the embedder is reachable."
    fi
  fi
fi
echo ""

# ---------------------------------------------------------------------------
# Summary
# ---------------------------------------------------------------------------

echo "====================================="
echo "Bootstrap complete."
echo ""
echo "Next steps:"
echo "  1. Open a fresh Claude Code session in any directory."
echo "  2. Verify the orchestrator identity loads at session start."
echo "  3. If this is a brand-new clone with no IDENTITY.md, the hook will"
echo "     emit a first-run onboarding invitation. Walk through"
echo "     onboarding/IDENTITY.md.example to author your identity, and"
echo "     onboarding/MEMORY.md.example to seed orchestrator/memory/MEMORY.md."
echo "  4. Run /checkpoint at natural breaks to accumulate memory."
echo "     (The Stop hook auto-archives and vectorizes each session's"
echo "     transcript, even if you don't invoke /checkpoint.)"
echo ""
