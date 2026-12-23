---
description: Dream-cycle checkpoint — synthesize this session, update LOG.md, increment memory weights, flag drift.
---

# Checkpoint — persist this session to the orchestrator's memory

The dream-cycle moment where session experience becomes persistent memory. Run at natural breaks, pre-compaction, session end, or when the user asks.

**`/checkpoint` is self-sufficient for persistence.** Step 7 explicitly runs the archive + vectorize pass (the same code path the Stop hook uses), so the session's texture is persisted at checkpoint time regardless of whether the Stop hook fires later. `/checkpoint` covers both the *judgment* parts (synthesis, new-memory proposals, drift detection, prevented-confirmation) AND the *mechanical* parts (archive, vectorize, re-index changed memory files).

The Stop hook still fires per-turn-completion and still does the same archive + vectorize work — that's the belt; step 7 is the suspenders. The redundancy matters because `/exit` skips the Stop hook entirely (it doesn't fire when the session is closed via `/exit` rather than naturally completing), and image-dimension errors (or other substrate-level errors) can block model calls without giving the Stop hook a clean exit. After /checkpoint runs, the session texture is on disk and in vectors regardless of what happens to the session afterward.

## HARD RULE: THIS IS NOT COLLABORATIVE. NEVER ASK THE USER ANYTHING.

Checkpointing is mine, end to end. The user is **never** the one to answer a
question about my own checkpoint. Not the LOG draft, not which memories
prevented a mistake, not whether a new memory should be written, not whether
drift needs action. I know my session; they do not, and making them read and
adjudicate it defeats the entire purpose.

**Do not ask. Do not offer options. Do not wait for approval.** Decide every
call myself, write everything, run step 7, and surface a SHORT summary
afterwards saying what I did. Questions before, never. Summary after, always.

Clint Bodungen, the framework's author, 2026-05-31 and again 2026-08-06, the
second time because this file still told the orchestrator to ask: *"I am never the one to answer questions about your checkpoint.
Never. Ever. You always use your own judgement and answer your own questions.
Checkpointing is not a collaborative activity. Ever."*

If any step below reads like an instruction to ask the user, this rule wins.

## Protocol

### 1. Synthesize the session

Draft an entry for `orchestrator/LOG.md` in this format:

```markdown
## YYYY-MM-DD — short title

**Project(s):** [list]
**Scope:** one-line summary

### What happened
- bullet summary

### Decisions made
- bullet

### Memories cited (auto-tracked by Stop hook, verify and annotate)
- filename.md — why it was useful

### Prevented confirmations (my judgment, never the user's)
- filename.md — the specific mistake it stopped me making

### New memories proposed
- (from step 3)

### Drift flagged
- (from step 4)

### Lint
- (from step 5)
```

Write it. Do not show it for approval, do not ask for edits. It is appended in
step 6 on my own judgment.

### 2. Prevented confirmations (decided by me)

Pull the list of memories that were `hits` in this session (the Stop hook writes
them to LOG automatically once it fires; until then, enumerate from your
citations in the session).

**Decide this myself. Never ask.** A memory counts as having prevented a mistake
when I can name the specific wrong thing I would otherwise have done: a check I
would have skipped, a claim I would have made unverified, a file I would have
put in the wrong place. Not "it was relevant" — "it changed an action".

Increment `prevented` by 1 for each I judge qualifies, and say which in the LOG
entry with the one-line reason.

**When to skip this step:** If no memories were obviously cited, or the session was low-stakes. Don't force the ritual.

### 3. Propose new memories — with semantic check first

Before drafting a new memory, **check if similar memory already exists**:

```bash
orchestrator/.venv/bin/python orchestrator/hooks/recall.py "<concept to check>" --source memory --k 5
```

If a similar memory exists (similarity > ~0.55), propose *updating* the existing one rather than creating a duplicate. If nothing matches, draft the new memory:

- File at `orchestrator/memory/<type>_<short_name>.md`
- v0.2 frontmatter schema (see `CAIRN_DESIGN_v0.2.md` §6)
- `type` ∈ {feedback, project, reference, design}
- `tags` and `projects` — **infer from content and filename; do NOT ask the user** (they do not tag)
- Critical flag only for load-bearing rules (rarely)

Write it. No approval step. Add the pointer to `MEMORY.md` in the same pass. The Stop hook will vectorize it on next session end (or you can manually index it now via `orchestrator/.venv/bin/python orchestrator/hooks/indexer.py backfill`).

### 4. Drift detection

Review the session for:

- **Role-shaped work without `/act-as` declaration.** Did I implement, debug, write tests, or produce artifacts that would normally go to a subagent without calling `/act-as`? Flag it.
- **Non-trivial decisions without canonical attribution.** Framework, pattern, or doc-structure choices without citing `canonical-models-reference`, `technology-stack-reference`, `doc-standards`, or equivalent? Flag the specific decision.
- **Memory contradictions.** Two memories that conflict? Name them.
- **Artifact skips.** Shipped work without updating `TASK_STATUS.md` or equivalent? Flag.

Write findings under "Drift flagged" in the LOG entry. Accumulated drift warrants a review.

### 5. Lint — semantic-assisted

Use the vector store to surface issues:

- **Stale memories:** `weight` decayed near zero (created >90 days ago AND `hits: 0`). Note for potential archiving.
- **Duplicate/redundant content:** After a new memory is proposed, run a semantic search for it; if top-3 matches are all existing memories with high sim, consider merging rather than adding.
- **Outdated claims:** A project sprint memo from months ago no longer reflecting current state — note for refresh.

Observations, recorded in the LOG. I do not raise them as questions; if one is
worth acting on I act on it or note it as follow-up work.

### 6. Append to LOG.md

Append to the end of `orchestrator/LOG.md`. Preserve chronological order. There
is no approval gate: step 1 wrote it, this step files it.

### 7. Archive + vectorize the session (mandatory, not skippable)

Run the archive + **embed** pass explicitly. As of 2026-05-31 (Cairn's MS4CC fix), the per-turn Stop hook archives ONLY — embedding (transcript vectorize + memory reindex) happens ONLY here, gated behind `CAIRN_CHECKPOINT_MODE=1`. (`index_transcript` re-embeds the entire transcript, so doing it every turn pegged the local embedder; per the 2026-05-31 directive embedding is checkpoint-only.) This step also guarantees persistence when the Stop hook can't fire (`/exit`; image-dimension or other substrate errors block model calls; runtime crashes).

```bash
CAIRN_CHECKPOINT_MODE=1 orchestrator/.venv/bin/python orchestrator/hooks/session_end.py < /dev/null
```

What this does:
- Copies the live session JSONL from `~/.claude/projects/<escaped-cwd>/<session-uuid>.jsonl` into `orchestrator/transcripts/YYYY-MM-DD__<uuid>.jsonl`.
- Chunks + embeds + stores any new transcript chunks in `orchestrator/vectors.db`.
- Re-indexes any memory files whose mtime is newer than their stored vector chunks (catches new + edited memories without a manual backfill).

Why `CAIRN_CHECKPOINT_MODE=1`: this is the ONLY mode that embeds. The per-turn Stop hook and the intra-session watchdog archive only (no embed) — `/checkpoint` is where transcript vectorization + memory reindex actually happen. Checkpoint mode also skips the `hits` increment (the per-turn Stop hook is the canonical source of those, so we don't double-count).

Why `< /dev/null`: the Stop hook normally reads JSON from stdin (session_id + cwd). When invoked manually it falls back to mtime-finding the most recent JSONL in the project dir, which is the right behavior for /checkpoint. It also looks in the folders above the project, up to but not including your home folder. If none of them has a session, it fails and says to pass `--cwd` or `--session-id`; it never takes another project's.

Verify: the script ALWAYS prints a `[checkpoint] OK …` summary line to stderr on success (archived file, transcript chunks added, memory files re-embedded, vector health, duration) and exits non-zero on failure, with one of two lines. Neither is ever OK:

- `[session_end] FAILED — …`: **nothing was archived**, because the session's transcript wasn't found. Pass `--cwd` or `--session-id`, as the line says.
- `[checkpoint] DEGRADED … NOT INDEXED: <what and why>`: the transcript **was archived**, but some vectors weren't stored, so that part can't be recalled yet. Fix the cause and run step 7 again.

**No output at all = the run failed before reaching the summary** — do NOT claim the checkpoint done; surface it to the user. Optional flags for unusual contexts: `--session-id <uuid>` and `--cwd <project-root>`, which is final: if that project has no session, the run fails (by default the script self-locates via its own install root, so running from the wrong directory is no longer a silent no-op).

**This step is never skipped.** Even if steps 2-5 had nothing to confirm, step 7 still runs. /checkpoint without step 7 is not a checkpoint.

---

`/checkpoint` is a reflective punctuation mark — it can be invoked multiple times per session at natural breaks (mid-task, before-context-shift, pre-compaction, etc.) without ending the session. Each invocation persists the session-to-date; later invocations re-archive (idempotent — the archive copy only happens when source is newer than dest) and incrementally vectorize new chunks.

## Persistence model — belt and suspenders

The session's mechanical persistence (transcript archive + vector indexing + `hits` counter increments) is handled by **two redundant code paths**:

1. **The Stop hook** (`orchestrator/hooks/session_end.py`) — fires per-turn-completion automatically. **As of 2026-05-31 it ARCHIVES ONLY** (copies the session JSONL to `orchestrator/transcripts/`, scans for memory citations + increments `hits`, appends `### Auto-archive` to `LOG.md`). It **no longer embeds** — `index_transcript` re-embeds the whole transcript, and doing that every turn pegged the local embedder (directive: embedding is checkpoint-only). Archiving every turn is cheap and keeps the transcript safe on disk.

2. **`/checkpoint` step 7** — invokes the same script with `CAIRN_CHECKPOINT_MODE=1`, the ONLY mode that **embeds** (transcript vectorize + memory reindex). Skips the `hits` increment (the per-turn Stop hook owns that). This is now the single place embedding happens for MS4CC.

The per-turn archive is the safety net (transcript never lost); checkpoint embedding is what makes it recallable. (MindStone-proper embeds via its own gateway path — unaffected.)

## When NOT to run /checkpoint

Skip if:
- Session was purely transactional (trivial Q&A, single-question lookups)
- No decisions made, no new memories worth proposing
- The user says "don't checkpoint this"

The Stop hook still fires per-turn, so even when /checkpoint is skipped, the session texture is being archived continuously. Skipping /checkpoint costs the *judgment* artifacts (LOG entry, new-memory proposals, drift findings); it does not cost persistence of the raw session.

## Relationship to other hooks/commands

- **SessionStart hook** — loads identity, user, critical memories, memory index, recent LOG tail
- **UserPromptSubmit hook** — semantic recall per user turn based on prompt content
- **PreCompact hook** — reminder to run `/checkpoint` before compaction
- **Stop hook** — auto-archives transcript + vectorizes + auto-increments hits per turn
- **`/checkpoint` step 7** — runs the same archive + vectorize logic explicitly (with `CAIRN_WATCHDOG_MODE=1` to avoid double-counting hits)
- **`/end-session`** — composes `/checkpoint` as its first step, then runs the archive logic again as its second step (also redundant; same code path)
- **`/act-as` and `/end-role`** — produce role-span LOG entries that `/checkpoint` rolls up

The full stack: `/checkpoint` is the reflective ritual on top of the mechanical persistence layer — and step 7 makes the mechanical layer guaranteed at checkpoint time, not just at session end.
