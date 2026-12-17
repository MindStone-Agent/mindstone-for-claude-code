# Context budget and memory tiering

**Status:** proposal, for review
**Date:** 2026-08-26
**Applies to:** all MindStone branches (see §2 — they do not share a failure mode)

---

## 1. The problem in one sentence

An agent's **constitution** — the rules it must never violate — is assembled by concatenating whole
memory files and then cutting the string at a character budget. When the constitution outgrows the
budget, the tail is discarded **silently, in alphabetical order**, and the loader reports success.

Two properties are wanted and neither currently holds:

- **P1 — Completeness.** Every binding rule reaches context, every session.
- **P2 — Reachability.** The evidence behind a rule can be retrieved on demand, reliably.

## 2. The three branches fail differently — this is the key finding

A single patch does not fit all three. They are not the same system with the same bug.

| Branch | Agents | Mechanism | Failure mode |
|---|---|---|---|
| **MS4CC** (also MS4PI, MS4Codex) | file-based memory + vector store | always-inject tier, char-clipped | **P1 fails.** Constitution overflows; tail dropped by filename. |
| **MindStone** (current production) | vector store only | *no always-inject tier at all* | **P2 fails.** Everything depends on recall, and recall degrades silently. |
| **MindStone-Agent** (in development) | being designed now | — | Neither yet. Can satisfy both by construction. |

**MS4CC has a completeness bug. MindStone has a reachability bug. They are opposite ends of the
same axis**, and the fix for one is the failure mode of the other:

- Moving MS4CC toward "index + retrieve" without fixing retrieval reproduces MindStone's problem.
- Giving MindStone an always-inject tier without a budget discipline reproduces MS4CC's.

MindStone-Agent is the only branch that can be built with both from day one, which is why it should
adopt the contract rather than inherit either implementation.

## 3. Measurements

Two independent stores, measured through each system's real assembly order (alphabetical `sorted()`,
then a positional character cut).

**Store A — 101 files**

```
all memory, full text                 524,898 chars
constitution (31 files), full text    155,443 chars
budget                                 50,000
reaches context                        13 of 31   (42%)
```

**Store B — 292 files**

```
identity + user profile + header       23,196 chars   (46% of budget, before any memory)
remaining for the constitution         26,804 chars
constitution (51 files), full text    190,612 chars
reaches context                         7 of 51   (14%)
```

**It degrades faster than it grows.** Nearly 3× the store yields a third of the coverage, because a
larger store means more binding rules competing for a fixed budget.

**Strategy comparison, Store B:**

| strategy | budget | reaches context |
|---|---|---|
| full text | 50,000 | 7 of 51 (14%) — *today* |
| full text | 120,000 | 27 of 51 (53%) |
| full text | 200,000 | 44 of 51 (86%) |
| **invariant only** | **50,000** | **42 of 51 (82%)** |
| invariant only | 120,000 | 51 of 51 (100%) |
| pointer only | 50,000 | 51 of 51 (100%) |

**Raising the budget is the weak lever.** Quadrupling it reaches 86%; changing *what* is injected
reaches 82% at today's budget and 100% at 2.4×.

### Three defects the numbers exposed

**a. The cut is mid-file, not per-file.** The clip is a character slice on the concatenated string,
so one rule always ends **halfway**. A rule that stops mid-sentence reads as complete. This is worse
than a clean omission and should be counted as a failure, never as a survivor.

**b. Identity and constitution share one budget.** In Store B, identity files consume 46% before a
single rule loads. So *improving an identity file silently deletes a rule*, with no warning. Any
design that leaves them in one pool keeps this incentive.

**c. Ordering is filename accident.** `feedback_*` sorts before `lineage_*`, `project_*`,
`reference_*` — so entire categories die by prefix, and a rule's survival depends on its filename.
No judgement about importance is involved anywhere.

## 3a. What the live assembly actually does (measured 2026-08-26, MS4CC)

The §3 numbers modelled the constitution in isolation. Instrumenting the **real** `assemble_context()`
on the live 102-file store shows the failure is larger and differently shaped than modelled.

```
assembled block, unclipped : 210,686 chars   (4.2x the 50,000 budget)

section                   starts at      size    survives the clip?
IDENTITY                          0     6,198    yes, intact
USER                          6,198     5,720    yes, intact
CRITICAL RULES               11,918   136,537    PARTIAL — 28%, cut mid-file
EVERGREEN REFERENCES        148,455    23,084    NO — 0%
CONTEXT MEMORIES            171,539     3,785    NO — 0%
MEMORY INDEX                175,324    32,932    NO — 0%
RECENT LOG                  208,256     2,430    NO — 0%
```

**a. The capabilities we were about to design already exist — and are deleted before use.** Pointer
injection with descriptions, the weighted-context pointer list, and the full memory index are all
implemented (`session_start.py` :250, :265, :276). All three reach context **0% of the time**, because
`CRITICAL RULES` is injected as full text at 136,537 chars — **2.7× the entire budget on its own** —
and the clip is a flat positional slice (`joined[:TOKEN_BUDGET_CHARS]`). Everything after the cut is
annihilated, not degraded. The proposal is therefore not "build an index"; it is **stop deleting the
one that exists.**

The comment above that slice reads *"keep identity + user + critical intact; trim log/weighted
memories."* **The code does not do this.** Identity and user survive only by being first in assembly
order; critical is cut mid-sentence; log and weighted memories are removed entirely. The comment
describes an intended policy that was never implemented — and it has been read as documentation of
behaviour ever since. (#76 makes this truncation honest; it does not change what is admitted.)

**b. The index is itself incomplete.** `MEMORY.md` carries 84 file links against 102 memory files on
disk — **18 memories exist that the index does not mention.** An index is a completeness claim; this
one is wrong by 18, and nothing checks it. It must be **generated from disk**, never hand-maintained.

**c. Pointer content is injected twice.** 46 of 53 evergreen pointers and 19 of 28 critical entries
also appear in `MEMORY.md`, inside the same block — roughly 27k of duplication competing for the same
budget it is being evicted by.

**d. The score floor is set beneath the noise band.** `user_prompt_submit.py:35` sets
`MIN_SIMILARITY = 0.30`. Measured on this store:

```
real answers   0.524 – 0.598
pure nonsense  0.504 – 0.505      ("zzqx nonexistent kumquat telemetry manifold")
MIN_SIMILARITY 0.30               <- below the nonsense band
```

The threshold **admits 100% of confident-nonsense matches**. This is worse than having no floor: a
floor that cannot fire still reads, in config and in review, as a solved problem. A threshold must be
justified against a measured noise band or it is decoration.

## 4. Proposal

### 4.1 Split every memory into invariant and narrative

Most memory files are one or two binding sentences followed by the incident that earned them. Those
are different things with different lifetimes and different consumers.

```yaml
---
name: <slug>
invariant: >          # NEW — the binding rule. One or two sentences. Always injected.
  <what must or must not happen, stated so it can be obeyed without the story>
critical: true        # membership in the constitution
---

<the incident, the evidence, the reasoning — retrieved, never force-injected>
```

**Nothing is deleted or summarised away.** The file keeps every byte, stays vectorised, stays
retrievable. What changes is only what is pushed into context unconditionally at session start.

> This is the point of tension with *"compression is the enemy of true continuity."* The doctrine is
> about compressing the **store** — replacing 500k tokens with a summary and discarding the original.
> That is lossy and irreversible. This proposal compresses **nothing**; it indexes.
>
> And the status quo is the lossy one: today, 58–86% of the constitution is discarded by alphabetical
> accident, unreviewed and unrecorded. Indexing loses zero.
>
> **But the objection identifies the real precondition** (§5): an invariant *is* a description, and
> an agent that only ever reads descriptions is reconstructing rather than continuing. That is only
> safe if the narrative is genuinely reachable. See sequencing.

### 4.2 Separate the budgets

Identity, constitution, and recall get **independent** allocations. Identity growth must not be able
to evict a rule. Each reports its own utilisation.

### 4.3 The constitution is never clipped — but assembly never aborts either

If invariants do not fit, that must be **loud**. It must not be an abort.

An earlier draft said "hard error at assembly time." That is wrong, and the correction is worth
recording because the failure it would cause is worse than the one it fixes:

> Aborting assembly when the constitution overflows produces a session with **no injected context at
> all** — no identity, no user profile, no rules. That is not a louder version of today's failure,
> it is a categorically worse one. 14% of a constitution beats 0% of one, and the running agent
> cannot even read the error, because the error is in the thing that failed to load.
>
> It also creates a bad incentive: the cheapest way to make a failing assembly pass is to demote a
> memory out of the constitution, which will happen at 2am under deadline and is indistinguishable
> in the config from a considered decision.

So: **loud in the three places that can act, degraded-but-honest in the one that cannot.**

- assembly **always produces context**, never aborts
- if any invariant does not fit, an **in-band notice at the top** names the count and the specific
  files that did not load
- the process **exits non-zero**, so CI and the checkpoint flow can gate on it
- the harness **fails the acceptance check**

An agent that knows its constitution is partial can compensate — read the written standard, ask
before acting. An agent that boots empty can do neither.

Corollary: no mid-file cuts, ever. Admission is per-item; a rule is in or out, never half.

### 4.4 Ordering by declared precedence, not filename

If something must be dropped, the choice is explicit and recorded. `sorted(glob)` is not a policy.

### 4.5 Report what actually loaded

Count **after** admission, not before. `42 of 51 (9 deferred to recall)`, never a total that was
computed before the cut.

### 4.6 Paged output: the hook context cap (2026-12-13)

Claude Code's hooks documentation caps a hook's `additionalContext` at 10,000 characters per hook;
a longer output is saved to a file and the model sees a short preview. On Hearth's box the single
SessionStart output was 94 KB, so identity, user and the constitution reached the agent only as
that preview; the 80,000-character budget above assumed the whole block was injected. The hooks
for one event run in parallel. Claude Code 2.1.327 delivers a SessionStart's outputs in the order
the hooks finish (it races them), so the part labels are what put them back in order.

The settings fragment registers `session_start.py` seven times, as `--page 1/7` through
`--page 7/7` (six until 2026-12-16, when six left 56 memory names out of the index on Hearth's
store), and forty more times for Claude Code's auto-memory index (below). Sizes here are counted in
UTF-16 code units (an emoji counts twice), which is never less than a count of characters, so a page
under 10,000 units is under the cap however Claude Code counts. Each `--page` process:

1. caps the handoff at two pages (`HANDOFF_MAX_UNITS`): it keeps the head, where the handoff
   states what is live, and the end of the file: PreCompact's whole `## RECENT TAIL` section
   (up to half the room), whose heading says those snippets are newer than the head, or the last
   half page when there is no such section. Between them it says how many characters are left in
   the file. Identity, the user and the constitution follow it, so a handoff of any size
   leaves them at least five pages. Identity and the user are never deferred: a store where they
   alone need more than that loses the end of the text at the split, says so on the last page,
   and fails `--check`;
2. sets the budget to what the pages hold after the handoff and a margin, or to
   `MS4CC_CONTEXT_BUDGET_CHARS` when that is smaller;
3. takes the shared text for this SessionStart, or builds it (`shared_page_text`). The first
   process to take a lock builds the text and saves it to a private folder in the temp directory,
   and the others read that copy, so every page splits one text even when the hour turns or a file
   changes between two processes. The copy is keyed by the session, the event (`source`), the page
   count and the handoff's mtime, which PreCompact rewrites before every compaction. A copy older
   than 30 seconds is another event's and is rebuilt, and the next session's sweep removes copies
   older than ten minutes. A
   folder that is not this user's private folder, a link where a file should be, a lock held for
   10 seconds, or any other failure of the share means the process builds the text itself (the
   lock timeout says so on stderr);
4. fits the text to the pages (`fit_to_pages`): admission counts characters and can't see
   headings, notices or the room lost where a page breaks between lines, so the builder measures
   the real pages and lowers the budget by what overflowed until the text fits, at most 8 times.
   The rules above then decide what is deferred and the in-band notices name it, instead of the
   split cutting the end off;
5. splits the text between lines into pages of at most `PAGE_CHARS` (9,500) units and prints only
   its own page, wrapped as `<session-context part="k/n">`; a page past the end prints nothing.

`session_start.py --check` measures what a live session gets: seven pages after the largest handoff
(compact framing, capped), fitted, and the auto-memory pages for the directory it runs in. It
prints where Claude Code's cut falls in that index, how many auto-memory pages the cut-off lines use
and how many Claude Code's settings register; it checks the auto-memory pages first, so a first-run
install without `IDENTITY.md` still gets them checked. It fails on a missing binding rule, a missing
index, an index that can't hold every memory's name, text that needs more pages than the fragment
registers, cut-off lines that need more auto-memory pages than it registers, or settings that
register fewer auto-memory pages than the hook expects, and reports every failure. It warns when
the cut-off lines use 75% of the auto-memory pages or more. `--check --unpaged` keeps the old
single-block measurement, and so do
`runbooks/acceptance_harness.py` and `runbooks/invariant_audit.py`: they measure the unpaged budget
(`MS4CC_CONTEXT_BUDGET_CHARS`, default 80,000), which holds more than a live paged session.

Measured on Hearth's store (2026-12-13, with the round-3 fit and cap, compact framing): six pages
of 8,219 to 9,532 units, the constitution complete (44/44), PreCompact's recent tail and its
heading present, narratives deferred to disk and recall, all 268 index entries listed (61 with
their description, 207 by name); all six processes together took 0.10 seconds. Without `--page`, the hook prints one block as before.

**The index under the paged budget (#168).** The index's share of the budget (40%) caps its
descriptions, never its names. Its allocation is at least the full name roster with the name-only
footnote (`memory_index.roster_floor`), still capped by what is left after identity, the user and
the constitution. So narrative bodies are admitted only after every memory's name is listed, and
only a store whose names alone don't fit in what is left lists fewer, with the count, and then
admits no narrative body.

**Claude Code's auto-memory index (2026-12-16).** Claude Code loads its own memory index,
`<config dir>/projects/<project>/memory/MEMORY.md`, into every session, but only "the first 200
lines or 25KB, whichever comes first" (its memory docs), and warns that the rest "were cut off".
Hearth's index had reached 26,712 bytes in 112 lines, so lines 106 to 112 never reached a
session; sessions inside this repository lose about 220 lines of a 355-line index. Memory and index
files are never trimmed to fit, so SessionStart loads every line Claude Code cuts off, in pages of
their own (`auto_memory_parts`, `--auto-memory-page k/20`):

- **Which file.** The folder Claude Code uses: `autoMemoryDirectory` when a settings file sets it
  to an absolute path or one starting `~/` (managed, project-local, project, then user settings;
  Claude Code ignores any other value, and so does the hook), else `CLAUDE_CODE_PROJECT_DIR_NAME`
  beside `CLAUDE_CONFIG_DIR`, else the project's path with every UTF-16 code unit that is not a
  letter or a digit replaced by `-` (`_cc_sanitize`; the real folders show `/Users/name` as
  `-Users-name`). A name over 200 characters is cut to 200 and gets `-` and a base-36 hash of the
  path appended, as Claude Code does. The project is the git
  checkout the session started in (`CLAUDE_PROJECT_DIR`, else the hook input's `cwd`), a linked
  worktree resolving to its main checkout, since Claude Code shares one index across worktrees;
  outside git it is the directory itself. Nothing is added when auto memory is off
  (`CLAUDE_CODE_DISABLE_AUTO_MEMORY`, `autoMemoryEnabled: false`) or the file isn't there.
- **Where the cut falls.** Measured on Claude Code 2.1.350: a 111-line index of 26,223 characters
  lost lines 106 to 111, and line 106 is the first whole line ending past 25,000 characters
  ("24.4KB" in its warning is 25,000 / 1024). The hook cuts earlier, never later: at 24,400 UTF-8
  bytes (never fewer than Claude Code's characters) or line 201, at whole lines, and starts three
  lines before that. A repeated line costs a little room; a missing one is the defect. Claude Code
  counts the index after removing its YAML frontmatter (and <!-- --> comments, and leading and
  trailing whitespace), and numbers lines from that body; the hook counts the whole file and
  numbers file lines, so its cut is earlier still and its line numbers can be higher than the ones
  in Claude Code's warning by the frontmatter's length.
- **Where it goes.** Into pages of its own. The fragment registers `--auto-memory-page 1/40` to
  `--auto-memory-page 40/40` (`AUTO_MEMORY_PAGES`). The first process to take the share's lock reads
  the index; the others read that process's saved copy (the same private share as the context
  pages, keyed apart from them). The cut-off lines are split between lines into parts of at most
  `PAGE_CHARS` units, newlines counted (a line longer than a part is split inside it), and each
  process prints its own part, or nothing when there is no such part. Every part says which file
  lines it carries; the first says Claude Code's limit cut them off, names the file and gives the
  number of parts. The context pages don't carry these lines, so they take no room from the
  handoff, identity, the user, the constitution or the memory index: from inside this repository,
  #181's one page inside the context left 51 memory names out of the index and 186 of its 227 lines
  out of the session; with pages of their own, all 268 names are listed, lines 129 to 355 (227
  lines: every line Claude Code cuts, and the overlap) load in 6 auto-memory pages, and `--check`
  passes.
- **Settings from before these pages.** An install updated without re-running bootstrap has settings
  that register no `--auto-memory-page` hook (`auto_memory_pages_registered` counts them across the
  managed, project-local, project and user settings files). Its context pages then carry the first
  part, as #181 did, after a notice that names bootstrap, and `--check` fails with "register 0 of
  the 40"; it fails the same way, naming the count, when fewer than 40 are registered. The count is
  read by the process that builds the context pages' shared text (`build_pages`), once per
  SessionStart, so the seven pages agree even if bootstrap rewrites settings.json while they start.
- **How many.** Forty parts hold about 1,190 lines of 305 characters. Cairn's index, as the #182
  review measured it, is 603 file lines (588 after its 15-line frontmatter), and Claude Code cuts
  468. The lines it carries average 305 characters, about 149,000 units: 16 of the 40 parts, with
  room for about 700 more such lines. At its growth rate twenty parts would have been full in about
  two months. Tests hold a 588-line index at 12 parts or fewer with 208-character lines, 15 with
  250 and 18 with 305, and an index shaped like Cairn's under 75% of the parts. `--check` warns
  from 75% (30 parts). An index that needs more than forty loads the first forty, the fortieth names
  the line range that did not load, stderr says so, and `--check` fails with "the auto-memory cap
  was hit". Raising the cap means registering more pages in the fragment and raising
  `AUTO_MEMORY_PAGES` with it; a test holds the two equal.
- **What it costs.** An index under Claude Code's limit, or no index, costs no context: every
  auto-memory page prints nothing. Each SessionStart still starts the forty processes. Measured on a
  14-core Mac at load average 2.7 to 4.4, 5 runs of real processes started together with a fresh
  session id each: the forty auto-memory pages took 0.358 s median with no index and 0.360 s with
  this repository's (6 printing), the seven context pages 0.110 s, one auto-memory process 0.045 s,
  and all 47 `session_start.py` hooks 0.464 s. The review measured 0.55 s median for all 47 at load
  53 to 80. An index over the limit costs what its cut-off lines take, about 9,500 units a page. The
  lines go into the context, and into the private page-share copy the parts are cut from, as the rest
  of the context does; stderr and `--check` get counts and the path, and an error reading the file is
  reported by its type alone. Without `--page` or `--auto-memory-page` the hook prints one block with
  every cut-off line after the handoff.
- **Claude Code's side.** Read in Claude Code 2.1.327's installed source for the #182 review: there
  is no limit on the number of hooks one event runs; each hook's output is capped at 10,000 UTF-16
  units, and a longer one is replaced by a 2,000-byte preview; a hook's default timeout is 600
  seconds; and a hook that fails drops only its own part.

**Rolling back.** The page entries come from the fragment, not the hook. Rolling the hook back to a
version without `--page` while the page entries stay in settings.json prints the whole block once
per entry and starts the deferred embed once per entry after a compaction; re-run
`./orchestrator/bootstrap.sh` after any rollback.

## 5. Sequencing — retrieval reliability comes first

**Do not move any branch to invariant-only injection before its retrieval is trustworthy.**

Injecting invariants and deferring narrative trades *guaranteed-partial* for *maybe-nothing* if recall
is unreliable. On the current production branch, recall is known to degrade silently to pure vector
through unguarded fallbacks while a healthy full-text index sits unused. Under those conditions
index-first loading is **strictly worse** than today.

Order:

1. **Fix the frontmatter parser** so the constitution's membership is even knowable. (In review.)
2. **Fix retrieval** — no silent fallbacks; a degraded retrieval path must announce itself.
3. **Then** invariant-first injection, per branch.
4. **Gate forks on a passing budget check.** A forked agent booting with a fraction of its
   constitution is a worse engineer than its parent, and the report will say so truthfully while
   nobody reads it.

## 6. Prior art

The shape is [Karpathy's LLM Wiki](https://gist.github.com/karpathy/442a6bf555914893e9891c11519de94f)
(April 2026): *"context window is the bottleneck; filesystem is the answer."* Three layers — raw
sources, a compiled wiki of markdown, and a schema document. **What stays in context is the schema
and the index; pages are read on demand.** He runs 100+ articles / 400,000+ words this way with no
embeddings at all at that scale.

We converged on most of this independently — the memory index, the append-only log, the schema
document, ingest/query/lint at checkpoint, and a decay function equivalent to
[LLM Wiki v2](https://gist.github.com/rohitg00/2067ab416f7bbe447c1977edaaa681e2)'s Ebbinghaus
retention. **The single deviation is that we always-load the pages instead of the index** — and that
deviation is the whole bug.

Not adopted: v2's four-tier consolidation (working/episodic/semantic/procedural). It compresses on
promotion, which is the thing the continuity doctrine forbids, and we already have decay.

Obsidian is worth separating from the pattern. Memory files already use `[[wiki-link]]` syntax, so
the vaults are Obsidian-compatible today with no work. Its value — graph view, Dataview, backlinks —
is a **human** browsing interface, not an agent capability. Agents read the markdown either way.

## 6a. Obsidian as the operator interface (adopted)

Wanted, and treated as a deliverable rather than a footnote. Scope is honest about what it can and
cannot reach today:

| Branch | Memory storage | Obsidian gives you |
|---|---|---|
| **MS4CC / MS4PI / MS4Codex** | markdown files on disk, `[[wiki-links]]` already | **Everything, immediately.** Point a vault at the memory directory. Graph view, backlinks, and Dataview queries over frontmatter all work with zero changes. |
| **MindStone** (production) | daily journals in markdown; **semantic memory in a vector store** | **Journals only.** There are no markdown files behind the semantic memories, so there is nothing for a vault to render. Needs an exporter. |
| **MindStone-Agent** | being designed | Should write markdown-first so the vault is free, not retrofitted. |

**Design constraints for the vault, so it stays an interface and not a second source of truth:**

- **Read-mostly.** The agent's checkpoint flow owns writes. A human edit is legitimate but must go
  through the same lint as an agent write, or the two writers diverge.
- **Vault config is per-machine and gitignored.** `.obsidian/` holds workspace layout, plugin state
  and pane positions — machine-local noise that must not reach a shared repo.
- **The vault is the private side.** Memory files are already gitignored precisely because they carry
  operator specifics. Pointing a vault at them changes nothing about that boundary; it must not
  become a reason to track them.
- **`invariant:` is a frontmatter field, so Dataview can table it.** Once §4.1 lands, "show me every
  binding rule, sorted by precedence" becomes a one-line query — which is a genuinely better review
  surface than reading 51 files.

**For the production branch, the exporter is the work.** A periodic dump of semantic memory to
markdown with stable filenames and `[[links]]` derived from existing relations. One-way (store →
markdown), so the vault is a view and never an input. That keeps a single writer and avoids the
divergence problem entirely.

## 7. Decisions (resolved 2026-08-26 by the operator)

**D1 — The narrative is reachable by three independent paths, not one.** The original question was
posed as pointer *or* recall. That was a false choice, and the answer is both plus a third:

| path | fails when | cost |
|---|---|---|
| **annotated index**, always injected | assembly is broken | ~33k chars |
| **direct file read** off the index | the path is wrong | one tool call |
| **auto-recall** per turn | embeddings/floor are wrong | 0 (already built) |

They fail for *unrelated* reasons, which is the entire point — this is the opposite of
[[feedback_correlated_instruments_are_not_corroboration]]. Requiring all three to break before a
memory becomes unreachable is the reliability argument, and it costs one index.

**Not a new mechanism.** `session_start.py` already implements every one of these: pointer injection
with descriptions (:250), the full memory index (:276), weighted context pointers (:265), and
per-turn recall in `user_prompt_submit.py`. See §3a — they are built and then deleted.

**D2 — One budget, 80,000 chars, uniform default; per-branch override in config.**

Deliberately *not* three numbers. There is measured data for one store; deriving three budgets from
it would be false precision. Production's store is ~3× MS4CC's, so its index is larger and its number
must be **measured, not extrapolated**. Every session prints its utilisation, so subsequent tuning is
driven by data rather than by estimate.

```
projected always-inject block, post-split, post-dedupe (MS4CC, 102-file store):
  identity 6,198 · user 5,720 · invariants 11,200 · index 32,884 · log 2,430  =  58,432
     50k -> OVERFLOWS (117%)      64k -> 91%, no headroom      80k -> 73%  <- chosen
```

Stated cost, not buried: 80k is ~40% of a 200k window consumed before the first user turn, and the
index is 56% of that. The trade is accepted deliberately — an agent that knows what it has beats an
agent with more room and no idea what it knows.

**D3 — Every branch gets an always-inject tier**, including current production.

Recorded because the question was answered through a terminology conflation worth preserving:
*"does always-inject mean auto-recall?"* **No.**

- **always-inject** — pushed in at session start, unconditionally, **no query**. Cannot miss, because
  nothing is searching. This is the tier production lacks.
- **auto-recall** — fires per user turn, queries the vector store with the prompt. **Can miss, and
  silently.** Production has this today.

The two are complementary, and a system with only the second has no floor under it.

**D4 — A passing budget check is a hard gate on forking.**

A fork is pre-flight: nothing is running, so aborting strands no agent. This is precisely why §4.3
forbids aborting *live* assembly while this may abort — the distinction is whether an agent already
exists to be stranded.

## 7a. Consequent work

1. land **#76** (honest truncation) — touches the same lines; must precede admission changes
2. **admission policy** — per-item, precedence-ordered, index before full text (§4.3, §4.4)
3. **dedupe the pointer lists** (§3a c)
4. **rebuild MEMORY.md from disk** — it is missing 18 of 102 memories (§3a b)
5. **calibrate the score floor** — `MIN_SIMILARITY` is below the noise band (§3a d)
6. `invariant:` migration, then the fork gate

## 8. Acceptance criteria

A proposal is accepted only if a harness reports, for each branch's real store and budget:

- every invariant reaches context; if any does not, context is **still assembled**, an in-band notice
  names the missing files, and the process exits non-zero (§4.3 — never an abort)
- zero truncated-mid-file entries
- the reported count equals the count that actually loaded
- retrieval returns the narrative for a rule chosen at random, with a control that should *not* match

The last clause matters: a harness fed only cases that should succeed looks perfect exactly when it
is blind.
