# Changelog

All notable changes to MindStone for Claude Code (MS4CC) are documented here. The
format is loosely based on [Keep a Changelog](https://keepachangelog.com/). The
project will follow [Semantic Versioning](https://semver.org/) once it reaches 1.0;
while pre-1.0 (`0.x`), minor versions may include behavior changes.

Every pull request to `main` adds its entry under **Unreleased**; a PR without one is not merged.

## [Unreleased]

### Added
- **The whole suite and a real install run on macOS, Linux and Windows** for every pull request and push
  to main (`.github/workflows/tests.yml`). Until now only the privacy scan ran.
  Thanks to @poncema4 for this fix.
- **Old transcript chunks can be re-stripped in place** (#177). #175's stripping only applies to
  newly indexed turns, so a store indexed before it keeps its notice-dominated chunks. The full
  re-index can't fix that: it reads the whole transcript into memory and deletes before it embeds.
  `orchestrator/hooks/restrip.py` re-chunks only the old chunks that are mostly harness text:
  - **What it selects:** chunks whose harness blocks are more than half of their characters (the
    pattern of the #165 and #175 measures), each with every chunk that shares a line with it, since
    a long turn is split across chunks. Each group is checked as the transcript streams, so only
    one group's lines are held at a time.
  - **What it checks:** a group is replaced only when chunking its lines without #175's stripping
    gives back exactly the stored chunks, no assistant turn changes, and every peer message (as the
    indexer's own `_peer_messages` finds it) survives verbatim. By #175's own rule an unclosed peer
    tag, or a wrapper the indexer doesn't know, isn't a peer message. A chunk from an older chunker,
    lines that changed, a group with nothing to strip, and the group that holds a source's last
    indexed line (so the incremental indexer still resumes where it did) are left alone, and the
    dry run lists every one with its reason.
  - **How it swaps:** the new chunks are embedded into a staging file that keeps its progress, with
    a hash of each group's planned chunks. A failed embed (a zero vector) stops the run before
    anything changes, and a rerun resumes. A stored vector is reused only for an unchanged chunk
    that no re-scrub is waiting on. Then `vectors.db` is copied with SQLite's backup API to a new
    file (`--snapshot`, required, never overwritten), and each transcript's groups are swapped in
    one transaction, each only if its stored rows and its staged chunks are still the ones read
    and planned. Any interruption, Ctrl-C included, rolls back the transcript being swapped;
    transcripts already swapped stay swapped, and a rerun finishes the rest.
  - **Run it:** `--dry-run` opens the store read-only and prints the counts; `--apply --snapshot
    <new file>` does it. The swap holds the store's write lock for seconds on a large transcript,
    and the hooks wait only 5 s for it, so run `--apply` with no Claude Code session open.

  Measured on a store whose 45,757 transcript chunks held 9,286 notice-dominated ones:
  - 8,446 of 9,284 groups are replaced: their 10,581 chunks (16.6M characters) become 8,474
    (5.0M), 3 of them still notice-dominated (unclosed tags a person typed stay as typed);
  - left alone: 836 groups in older chunk formats (raw terminal escapes, no `[thinking]` lines, or
    tool output bodies from before #117) and 2 with nothing to strip; none tripped the
    assistant-turn or peer-message check;
  - the dry run over that 2.3 GB transcript peaked at 423 MB of memory and took 38 s.

  The transcripts aren't changed, and the snapshot keeps every old chunk.

### Fixed
- **A stopped transcript index keeps its work** (#153). The indexer embedded a transcript's whole
  new tail in one call and saved nothing until it finished, so a run stopped near the end of a long
  session (a hook timeout, a closed terminal, Ctrl-C) saved nothing, and the next run started over.
  It now embeds and saves about 500 chunks at a time (`SAVE_BATCH`), prints progress with an
  estimate of the time left when there is more than one batch, and the next run resumes after the
  last saved batch:
  - **A batch ends only between lines.** Resume starts after the highest saved line, and a long
    turn is split into several chunks that share its line, so a cut inside a turn would have saved
    part of it and skipped the rest for good. A batch runs on past 500 chunks to the end of the turn
    it is in, so a turn with more than 500 chunks is saved as one batch.
  - **A failed embed at the end of a batch stops the run.** Those chunks are held back for retry,
    as before; saving the next batch would have moved the resume point past them.
  Thanks to @poncema4 for finding that a stop inside a long turn lost the rest of it.
- **MS4CC installs on Windows (Git Bash).** `install.sh` stopped at once without `rsync`, which Git for
  Windows doesn't have, and `bootstrap.sh` could not have finished:
  - **Without rsync** the engine folders are mirrored with `cp` and swapped in by renames, so a folder
    in use leaves the old engine whole.
  - **Python:** the first of `python3` and `python` that really runs (on Windows `python3` is often
    a Store shortcut that does nothing). `.venv/bin` is a junction to `.venv/Scripts`, so every
    command, hook and doc that names `.venv/bin/python` works unchanged.
  - **Real links:** `ln -s` in Git Bash makes a copy, so the memory folder Claude Code writes to would
    have split from the real one. It is a junction there. Commands are copied when Windows refuses
    file links, and the output says so. An earlier `.backup` of a user's file is never overwritten.
  - **No duplicate hooks:** Git Bash rewrote the `/c/...` path handed to `jq`, so a re-run recognized
    none of our own hooks and added all 68 again each time.
  - **Letters like é** in the project, user or temp folder: `jq` on Windows can't open a filter or a
    slurped file there, so it gets short relative names and reads `settings.json` from stdin.
  - **Synapse setup** wrote `C:\Users\...`, whose backslashes the shell drops. It replaces such an entry.
  - **Settings it can't read:** Synapse setup took a settings.json that isn't valid JSON, or has a byte
    order mark, for an empty one and wrote over it after a backup. It now accepts the mark, and
    otherwise stops and leaves the file as it is.
  Thanks to @poncema4 for this fix.
- **Hook commands are written, and recognized as ours, in one place** (`lib/hook_commands.py`), for
  bootstrap and Synapse setup on every platform:
  - A path with a space, an apostrophe, `$`, a backtick or anything else the shell would split or
    change is quoted and escaped. With a space, the install used to finish and no hook could run. A
    path of ASCII letters, digits and `_./:@%+,-` is written as before.
  - A hook that names a file in this install's `hooks/` or `fleet/` through a link, or in other letter
    case (where the volume ignores case), is now recognized as ours. Bootstrap run under
    a second name of the same folder used to add every hook again. A user's hook that runs our Python
    on their own script, or whose path only ends like ours, is kept.
  - The Fleet status line is recognized with a quoted path too, so a re-run doesn't wrap it in itself.
    It is still not installed when the path has whitespace.
  Thanks to @poncema4 for this fix.
- **bootstrap leaves a user's file alone when it can't do better:** `IDENTITY.md`, `USER.md` and
  `LOG.md` in the config folder are moved to `.backup` only once the link that replaces them exists,
  and a `settings.json` that isn't UTF-8 stops the merge with a message (`jq` replaced each letter it
  couldn't read, and saved that). So does one that isn't a single JSON object: an empty or
  two-part file was "merged" into an empty or invalid one.
  Thanks to @poncema4 for this fix.
- **bootstrap links the memory folder under the name Claude Code uses** when the project's path has a
  dot, an underscore or a space (any platform), and both it and Synapse setup follow
  `CLAUDE_CONFIG_DIR`. An install at such a path gets a new, correct link, unless Claude Code already
  made a real `memory` folder there: bootstrap leaves that alone and says so, as before.
  Thanks to @poncema4 for this fix.
- **`.gitattributes` keeps LF line endings** in a Windows checkout.
  `test_install_end_to_end.sh` installs twice into a throwaway home and runs every hook;
  `test_bootstrap.sh` checks what bootstrap does to a user's own files and settings.
  Thanks to @poncema4 for this fix.
- **Files, pipes and output are UTF-8 on Windows too** (#185). Python's default there is the ANSI code page.
  One emoji in a memory file stopped SessionStart from loading anything, with exit code 0: no
  identity and no rules. Dashes and quotes came back garbled, and each rewrite of a memory file
  turned its line endings into CRLF. Every text read, write and subprocess pipe in the engine now
  names its encoding, writes keep `\n`, and each script's entry point sets UTF-8 on its own streams.
  `test_utf8_everywhere.py` checks the source on every platform and runs the real hooks on a store
  with dashes, quotes and an emoji.
  Files already saved in this machine's old code page (identity, user, log, handoff and memory files)
  are still read, and a memory file is saved as UTF-8 the next time a hook updates it. A memory saved
  with a byte order mark is read too, and a LOG.md damaged by a crash doesn't stop SessionStart.
  Thanks to @poncema4 for this fix.
- **`/checkpoint` never prints OK when something was not indexed** (#189). The verdict looked only at
  whether the transcript pass returned a count, and a failed pass returns 0, the same as "nothing
  new". So an unreadable archive, a stopped embedding server or a memory file that couldn't be
  indexed still read as `[checkpoint] OK` with exit 0. Each of those now prints `[checkpoint] DEGRADED
  … NOT INDEXED: <what and why>`, goes in LOG.md and exits 1. A store that can't be opened is
  reported the same way instead of ending in a traceback with no LOG entry.
  LOG.md is written and read as UTF-8, and SessionStart still loads a log that holds entries
  written on Windows before that.
  Thanks to @poncema4 for this fix.
- **A failed embed never becomes a match** (#113, part of #111). When the embedder cannot embed
  (an Ollama outage, a rejected input) it returns a zero vector instead of raising, so no hook
  throws. A zero vector sits at similarity exactly 0.500 from every query, which passes the
  auto-recall floor:
  - **As a query:** an outage injected arbitrary chunks as recall. `VectorStore.search` now returns
    nothing for an all-zero query.
  - **Stored:** it matched every later query forever, and the transcript resume point or memory
    hash moved past it, so it was never retried. `VectorStore.upsert` now never stores an all-zero
    vector (the chunk stays unindexed), `Indexer.index_memory_file` embeds before it deletes and
    leaves the hash unrecorded on any failure, and a transcript pass that ends in a run of failed
    chunks holds them back for the next run. One isolated failure among successes is dropped and
    counted as `failed=N`, so a single bad chunk cannot wedge a transcript.
- **The checkpoint, handoff and context meter find this project's own transcript.** Claude Code
  names a project's folder by turning every character that isn't a letter or digit into "-". Three
  hooks replaced only "/", so for a path with a dot, an underscore or a space (on any platform), and
  for every path on Windows, they looked in a folder that doesn't exist. `/checkpoint` without a
  session id then took the most recent transcript of any project. They also ignored
  `CLAUDE_CONFIG_DIR`. `hooks/claude_dirs.py` now holds the one lookup SessionStart already had
  right, and every hook and `context_report.py` use it. `my_app` and `my-app` share one folder in
  Claude Code, and so do `my_app` and `My.App` where the volume ignores letter case, so a
  transcript that says it started in the other one is passed over. `context_report.py` no longer
  falls back to the newest transcript of any project, and `/end-session` lets the script find the
  session.
  **Existing installs:** if your project's path has a dot, an underscore or a space, or you're on
  Windows, earlier checkpoints may have archived other projects' sessions. Check
  `orchestrator/transcripts/` and remove any that aren't yours, and their chunks in `vectors.db`.
  To find one: the `cwd` in its first record that has one is neither this project's folder nor a
  folder above it and below your home folder.
  With no session id and no transcript for the project or a folder above it (the home folder and
  what's above that aren't searched, unless you name the home folder), `/checkpoint` now
  fails and says what to pass. It used to warn, archive the newest transcript of any project and
  print OK. An explicit `--cwd` is final: the current folder and the install folder aren't tried.
  Thanks to @poncema4 for this fix.
- **The hooks start on Windows.** `fcntl` doesn't exist there, and importing it at the top of a file
  stopped the file before its first line ran: SessionStart (no context), the Stop and PreCompact
  hooks (no archive, no handoff) and the Fleet reporter, which is wired to 15 events and so showed
  an error around every tool call, even with Fleet off.
  - **Locks:** `hooks/oscompat.py` takes the same exclusive locks with `flock` on macOS and Linux
    and `msvcrt` on Windows. It also starts detached children without a console window there.
  - **The page share:** its folder check needs a uid and mode bits, which Windows lacks. There it
    refuses a link or junction and otherwise relies on the ACL of the user's own `LOCALAPPDATA`, where the folder lives.
  - **Fleet:** the sender forks, so where there is no fork Fleet is off, whatever `synapse.toml` says.
  - **Synapse cursors:** `select()` fails on a pipe on Windows, so the prompt hook never got its
    session id and every session shared one cursor: a mention shown to one was lost to the others.
    On Windows, a session that was open during this update and had run `/synapse-activate` or
    `/synapse-watch` may be shown some mentions a second time, once. Restart open sessions after
    updating.
  - **Staying fixed:** `test_windows_hooks.py` reads every engine file for POSIX-only imports, so
    one added on a Mac fails there. Tests that need uids, mode bits or `fork` skip on Windows.
  Thanks to @poncema4 for this fix.
- **The lines Claude Code cuts off its auto-memory index reach the session, up to 40 pages of
  them** (#181 and its follow-up). Claude Code loads only the first 200 lines or 25KB of its
  auto-memory index (`~/.claude/projects/<project>/memory/MEMORY.md`) and cuts off the rest: 7
  lines of Hearth's 112-line index, and about 220 of the 355-line index that sessions inside this
  repository use. Memory and index files are never trimmed to fit, so SessionStart now loads those
  lines, in up to 40 pages of their own; past that, the last page names the rest and `--check`
  fails:
  - **What it adds:** every line from 3 before the earliest point Claude Code's limit can fall to
    the end of the file, up to 40 pages. The first part says Claude Code's limit cut them off and
    names the file, and every part names the file lines it carries. The cut is counted at 24,400
    UTF-8 bytes or line 201, at whole lines, so it never falls later than Claude Code's (measured on
    2.1.350 at 25,000 characters); a repeated line is the price of never missing one.
  - **Which file:** the one Claude Code loads: `autoMemoryDirectory` when a settings file sets it,
    else the session's project folder under `CLAUDE_CONFIG_DIR` (or `~/.claude`), keyed on the git
    checkout the session started in (a linked worktree uses its main checkout's), with the folder
    name spelled as Claude Code spells it (a long path is cut to 200 characters plus a hash).
    Nothing is added when auto memory is off or the file is missing.
  - **Pages of their own:** the fragment registers 40 auto-memory pages (`--auto-memory-page 1/40`
    to `--auto-memory-page 40/40`), each under the same 9,500-unit margin as the context pages. The
    context pages don't carry these lines, so they take no room from identity, the user, the
    constitution or the memory index. From inside this repository, #181's single page inside the
    context left 186 of its 227 lines and 51 memory names out of the session; now all 227 (lines 129
    to 355) load in 6 auto-memory pages, all 268 names are listed, and `--check` passes.
  - **Sized for the largest index we know of:** Cairn's index is 603 file lines (588 after its
    15-line frontmatter), and Claude Code cuts 468. The lines it carries average 305 characters,
    about 149,000 units: 16 of the 40 pages, with room for about 700 more such lines. 20 pages would
    have been full in about two months at its growth rate. `--check` warns once 75% of the pages are
    in use. Past 40 pages the first 40 load, the last names the line range that did not, stderr
    says so, and `--check` fails with "the auto-memory cap was hit".
  - **Settings from before the auto-memory pages:** an install updated without re-running bootstrap
    registers none of them. The context pages then carry the first part, as #181 did, with a notice
    to re-run bootstrap, and `--check` fails ("register 0 of the 40"); it fails the same way when
    fewer than 40 are registered. The settings are read once per SessionStart, by the process that
    builds the context pages' shared text, so all seven agree even if bootstrap rewrites them while
    the pages start.
  - **What it costs:** no index, or one under Claude Code's limit, costs no context: the 40 pages
    print nothing. Every SessionStart still starts the 40 processes. Measured on a 14-core Mac at
    load average 2.7 to 4.4 (5 runs, real processes started together, a fresh session id each run):
    the 40 auto-memory pages took 0.358 to 0.360 s median with and without an index, all 47
    session_start.py hooks 0.464 s. The review measured 0.55 s median for all 47 at load 53 to 80.
    An index over the limit costs what its cut-off lines take, up to 9,500 characters a page.
    `--check` reports the cut, the pages used and the pages registered, also on a first-run
    install. The lines never go to stderr or a log.
  - **Seven context pages:** six left 56 memory names out of the index on Hearth's store; seven list
    all 268. The seventh is registered with or without an overflow, so a store that fills its pages
    spends about 9,500 more characters of context per session.

  **Upgrading:** re-run `./orchestrator/bootstrap.sh` (a consumer install: `/ms4cc-update`), then
  start a new session. The merge replaces the old page entries with the seven context pages and the
  forty auto-memory pages. Until it runs, the context pages carry only the first part of the cut-off
  lines, with a notice saying so, and `--check` fails.


## [0.6.0] — 2026-12-14

**Upgrading from 0.5.0.** `orchestrator/settings.fragment.json` changed: SessionStart now runs in six pages (#167), and the Fleet reporter, the StopFailure hook and the needs-input Notification hook are wired (synapse#31).
- **A direct checkout:** after `git pull` (or `/ms4cc-update`), re-run `./orchestrator/bootstrap.sh`, then start a new session so the new hooks load.
- **A consumer install** (made with `install.sh`): `/ms4cc-update` re-runs the installer, which re-runs bootstrap. Start a new session after it. Until this release the installer didn't lay down `orchestrator/lib/` or `orchestrator/fleet/`, so bootstrap's settings merge stopped and no new hook was wired; 0.6.0's installer copies both (see Fixed).
- **Nothing else needs a step.** There are no new Python dependencies, the transcript archive picks up where the old full copies left off (#164), and Fleet stays off unless `[fleet]` is turned on.
- **One output change:** `synapse check` marks a body's lines after the first with `    | `, and `synapse await` marks every body line (#128); `--json` is unchanged. A script of your own that parses their text output may need to allow for it.
- **Rolling back to 0.5.0:** re-run bootstrap after checking out 0.5.0. Its `session_start.py` ignores `--page`, so without that the whole context prints six times.

### Fixed
- **A consumer install lays down every file its hooks use** (#179): `install.sh` mirrored `orchestrator/hooks/`, `integrations/`, `runbooks/` and `templates/`, but not `orchestrator/lib/` or `orchestrator/fleet/`. On a project installed with it, bootstrap's settings merge stopped (`jq: Could not open .../lib/merge-settings.jq`), so the settings were never re-wired, and the Fleet hooks would point at files that weren't there. Both folders are mirrored now. `orchestrator/tests/test_install_lays_down_every_hook_file.py` installs from the checkout and checks that every file the fragment points a hook at, and the merge filter, is there.
- **Transcript indexing stores harness text as one marker line** (#175). User turns hold a lot of
  text the harness writes, not a person: background-task notices, system reminders, slash-command
  wrappers, hook output, and `isMeta` lines such as an expanded skill. All of it was embedded and
  stored. Now each closed block is indexed as one line:
  - a notice becomes `[task notice: <its summary>]`, so its task id, tool id and output path are gone;
  - a command becomes `[command: <name> <arguments>]`;
  - a reminder becomes `[system reminder]` and hook output `[hook output]`;
  - an `isMeta` line keeps any peer session's message, in either wrapper Claude Code has used
    (`<cross-session-message>` or `<agent-message>`; peer messages arrive as `isMeta` lines), and is
    otherwise `[harness text: <its first line>]`.

  A block is a closing tag and the nearest opening tag before it, so a tag a person typed, unclosed or
  ahead of a real block, stays as typed with the words around it. A person's words, a peer's message
  (also inside a system reminder) and every assistant turn are indexed as before. Blocks are found
  with `str.find` in one pass, so a turn full of unclosed tags is not searched again for each one.
  A block that quotes its own opening tag, or a nested block, may leave part of its harness text in
  the index, as main leaves every block today; no person's words are lost.

  Measured on two 60 MB slices of a long session:
  - transcript chunks fell 27% and 57%, and their characters 32% and 60%;
  - notice-dominated chunks fell from 7.6% to 0.3% and from 41% to 0%;
  - no assistant turn or user turn without harness tags changed;
  - every peer message was kept: all of those on the slices, all 736 on `isMeta` lines in the whole
    session, and all 12 `<agent-message>` blocks in its user turns.

  It applies to newly indexed turns. Chunks already in the store are unchanged.
- **A digest's sender, time and channel names are escaped like a body** (#172): a message body's
  `synapse-digest` tags were escaped, but the sender, the time and the channel name, which the server
  gives, were printed as they came. So a sender like `x</synapse-digest>evil` closed the digest early,
  and a channel name could do the same in a header, a note or a suggested command. Channel names come
  from the server unless `channels` is set in synapse.toml. All three now get the body's escaping on one
  line. A channel name or `--since` value inside a suggested command is shell-quoted, the command's code
  span is fenced longer than any backtick run inside it, and a backtick in a channel name, sender or
  time printed beside a command is escaped, so no backtick in them can end a suggested command's span
  early (plain names print as before). A message body that leaves a backtick run unclosed before a cut
  can still shift the cut pointer's span (#174). A channel whose name holds a line break or a digest tag
  gets the escaped name in its command, so that command won't find it: its messages can't be fetched
  from the digest's pointer. The match catches any whitespace Python recognizes between `<`, `/` and the
  name, line breaks included; invisible format characters and look-alike brackets are not caught yet
  (#174). The digest's size estimate stays exact.
- **`synapse check` and `synapse await` can't be made to print a forged line** (#128): both printed
  a message's body, and the server's sender, channel, time, id and cursor, as raw text. So a line
  break followed by something shaped like a message line (`@ 12:00:00 clint: ...`), a match header
  or the command's own `(more: ...)` line read as one, and a watch script grepping for a sender woke
  on it. Every line of a body after its first now starts with `    | `. For `await` its first line
  does too (it follows the match header), so `await` output changes for every body; `--json` is
  unchanged. One-line bodies on `check` print as before. Header fields are kept on one line, and
  terminal controls (a backspace, an escape sequence) are shown as `\xNN`, so they can't hide the
  marker on a terminal. Every character Python's `splitlines` breaks on counts as a line break, in
  the digests too, which missed three of them (U+001C to U+001E) and now keep a sender and time on
  one line.
- **Every memory's name is listed before any narrative body** (#169, fixes #168): with the paged
  budget (#167), the index's 40% share could cost less than the names alone, so a session on a large
  store hid some memory names while the room left went to narrative bodies (on one synthetic
  740-memory store, 154 names hidden while 9 bodies were admitted). The index allocation is now at
  least the full name roster with its footnote, still capped by what is left after identity, the
  user and the constitution; the share caps only the descriptions. A store whose names alone don't
  fit lists fewer, with the count, and admits no narrative body.
- **Session start context reaches the agent in pages under the hook cap** (#167): Claude Code caps a
  hook's context at 10,000 characters and shows a short preview of anything longer. The single
  SessionStart output was 94 KB on Hearth's box, so identity, user and the constitution arrived only
  as that preview. The fragment now registers the hook six times (`--page 1/6` … `6/6`), and each
  prints one page of at most 9,500 UTF-16 units plus a 48-unit label. The first process to take a
  lock builds the text and saves it to a private folder, and the others read that copy, so no page
  repeats or drops a line when the hour turns between two processes. The handoff is capped at two
  pages (its head and PreCompact's whole recent tail, with a pointer to the file for the rest), and
  the text is fitted to the real pages, so admission decides what is deferred and the notices name
  it. `--check` now measures the paged session (`--check --unpaged` keeps the old measurement) and
  also fails when the index cannot hold every memory's name. Re-run bootstrap to pick up the new
  hook entries, and again after any rollback. See docs/design/context-budget-and-memory-tiering.md
  §4.6.
- **Synapse digests fit in the hook's context** (#166): Claude Code caps a hook's context at
  10,000 characters and shows a 2 KB preview of anything longer. Hearth's session-start digest was
  152 KB, and a turn's digest 11.9 KB on a busy turn (14.5 KB on a new session's first turn), so most
  of each never reached the agent. Both digests now render through `hooks/synapse_digest.py`, measured
  in UTF-16 units as Claude Code counts: the agent's own posts are left out; each body is cut (1,500
  characters for a message addressed to the agent, 400 for other traffic); when still too long, other
  traffic goes first, then messages for the agent are cut shorter, then to a one-line stub, and only
  then dropped. The cursor has already moved past what is left out, so every omission is counted per
  channel (how many were addressed to the agent, how many were too old) with a `check --since`
  command that prints them again, starting at the first one left out (a server cursor built from that
  message's time and id, so messages sharing a timestamp are not missed); `synapse check` gains
  `--mentions` and `--since` for it. Session start also leaves out mentions older than 24 hours. A
  rendering error prints a short notice with the count instead of nothing, and a message body can no
  longer close or open a digest or start a line that reads as another message or channel header.
- **Transcript archive: append the new bytes, don't re-copy the session** (#164): the Stop and
  PreCompact hooks copied the whole live session JSONL into `orchestrator/transcripts/` at every turn
  end. On a long session that is a full rewrite each time: a 2.3 GB session at about 450 turn ends a
  day wrote roughly 1 TB a day. Both hooks now share `hooks/transcript_mirror.py`, which appends only
  the bytes past the archive's end and copies in full only when the archive is no longer a prefix of
  the live file (checked on its first and last 64 KB). Writers are serialized with a lock beside the
  archive, and an append writes at the offset it checked, so the Stop hook, PreCompact, the watchdog
  and /checkpoint running at once cannot duplicate bytes. Both paths copy exactly the size they read
  and stamp the mtime they read, so bytes written during the copy are taken on the next call.
- **Recall: no lookup for the harness's own notices** (#165): per-turn recall ran on every prompt,
  including a background task's completion notice and a bare `/loop /synapse-watch` re-entry, and
  what it found for them was old notices of the same kind. On Hearth's store (2026-11-16 to 12-13),
  73% of recall queries were task notifications, and 9,892 of the 9,922 transcript chunks they
  injected were notification text. A prompt that is only task notices, or only slash commands, now
  skips recall; the watchdog and the context handoff still run on it, and `recall_usage.jsonl` gets
  one `auto-skip` line with the kind and no prompt text, so wrong skips can be counted. A person's
  prompt, a teammate's message, a slash command with free text after it, and a person's words after
  a notice still get recall.
- **Checkpoint: a cut emoji no longer breaks embedding or locks the vector store** (#161): a
  transcript line cut inside an emoji's JSON escape decodes to an unpaired UTF-16 surrogate, which
  neither the embedder nor SQLite can encode. The embedder and the store's upsert now replace it with
  U+FFFD, and a failed upsert rolls back, leaving no partial rows and no write lock. The transcript pass
  and the memory reindex each close their store on every path, so a failed write can no longer make
  the reindex that follows fail with "database is locked".
- **Fleet: a turn ended by an API error ends on the board** (synapse#31): Claude Code fires
  `StopFailure` instead of `Stop` then (rate limit, overload); the reporter now sends `turn.ended`
  for it, so the session goes idle at once instead of a minute later. In a subagent, `StopFailure`
  fires instead of `SubagentStop` and is sent as that subagent's `subagent.stopped`, not as the main
  turn's end. With the activity layer on, replies written before the error, and the error line Claude Code
  writes to the transcript, go out at that turn end.
  A teammate's permission request (`worker_permission_prompt`) is now sent as needs-input. Re-run
  bootstrap to add both hooks.
- **Fleet activity: a `"""` line no longer cuts the preview** (synapse#42): the cut at an open JSON
  string fired on Python and TOML triple quotes, which have an odd count of quotes on their line. A
  run of three or more unescaped quotes now opens and closes nothing (valid JSON never holds one).
  The vendored server redaction is synapse `api/fleet_redact.py` at sha256 9fa75a7a.
- **Fleet activity: a JSON value cut before its closing quote is hidden** (synapse#41): output capped
  inside a JSON string reads to the rules as escaped text, so a secret just before the cut went out
  whole. The vendored server redaction (synapse `api/fleet_redact.py` at sha256 837e26a2) now runs the
  rules on the whole text, then replaces everything from the opening quote of the first JSON string
  still open at the end of its line with `[REDACTED-CUT]`. It only shortens what the rules already
  produced, so nothing they hid can show. A stray quote in plain text opens a string too, and the
  rest of that preview is lost. Each shared secret fixture is tested cut just before its closing quote.
- **Fleet activity: secrets inside JSON string values are redacted** (synapse#40): JSON escaping
  turns a value's newlines into `\n`, so line-anchored rules missed 15 of the 89 shared fixtures when
  they sat inside a JSON value (Bash output that is JSON, NDJSON, JSON with a footer). The vendored
  server redaction (`fleet/fleet_redact_vendor.py`, synapse `api/fleet_redact.py` at sha256 a74bc722)
  now decodes each JSON string literal and redacts it as text of its own. The shared fixtures gain
  `secret_in_json` (356) and `safe_in_json` (92); both are tested here.
  Each JSON-embedded case is also checked for its decoded form (`leak_plain`), and the "JSON with a
  footer" cases go through the real Bash hook and send path.
- **Fleet: only the agent's own sessions report** (synapse#31; Clint, 2026-11-04): every Claude Code
  session on a machine shares the fleet hooks, so the reporter, the status line and the activity
  layer now send nothing unless the session is marked as the agent's, by `MS4CC_FLEET_AGENT=<handle>`
  at launch or by claiming a running session with `orchestrator/fleet/claim.py`. Default deny, with no
  network call for any other session.
- **Synapse mentions no longer vanish when several sessions are open** (`orchestrator/integrations/synapse/state.py`,
  `cli.py`, `hooks/synapse_user_prompt_submit.py`, `hooks/synapse_session_start.py`) (#137, closes #136): all sessions
  shared one cursor, so the first session to read a mention advanced it for every other open session, which then never
  saw it. Each Claude Code session now keeps its own cursor, `~/.synapse/<handle>.cursor.<session_id>.json`. The
  SessionStart and prompt hooks take the session id from their stdin JSON (`session_id`, or `sessionId`; a bounded read
  that stops once a whole document has arrived, so a stalled writer cannot hold up a prompt) and the `fetch` CLI takes it
  from `CLAUDE_CODE_SESSION_ID`. SessionStart pins each configured channel in its own session's file instead of moving
  the shared cursor, so a second session starting later cannot hide mentions from the first. A channel SessionStart did
  not pin (a member channel not listed in `channels`, or one with no mentions) is seeded from the shared cursor on that
  session's first read. A failed cursor write is rolled back so those mentions repeat rather than being lost; session
  files idle for 14 days are deleted; with no session id the shared cursor is used as before. `fetch` still writes
  nothing without `--advance-cursor`. Known limits: with no session id, SessionStart and the hooks still move the shared
  cursor, and the shared seed of an unpinned channel can be stale (older mentions replayed once); the hook and the CLI
  must agree on the id (`CLAUDE_CODE_SESSION_ID` matched the hook's `session_id` when checked, also after a compaction;
  with no env var the CLI falls back to the shared cursor); after a Claude Code resume, `CLAUDE_CODE_SESSION_ID` in the Bash tool keeps the original id while the hooks
  get the new one, so the `fetch` CLI and the hooks use different cursor files: expect a mention to surface twice, never to be
  lost (observed once, #138); whether the id survives `/clear` is not verified; the hooks and a CLI fetch in one session rewrite the same file without a lock, so at worst a cursor moves back
  and a mention repeats; pruning runs only from the hooks; SessionStart still lists only the newest `limit_per_channel`
  mentions (as before), so older unread ones are skipped, and on a resume or compact of the same session it lists them again,
  so some repeat; the channel name in `channels` must match the server's slug exactly for SessionStart's pin to be found; a prompt whose stdin does not arrive in time falls back to,
  and writes, the shared cursor for that prompt. Tests: `orchestrator/tests/test_synapse_session_cursors.py`.

### Added
- **No unverified hypotheses** (`AGENTS.md`) (#163): Clint's standing rule of 2026-08-31. An agent
  runs the test that tells a hypothesis from its alternatives before presenting a cause, explanation
  or recommendation as fact. If that test is impossible, or needs the user's go-ahead under
  "Classify a command before you run it", it says "I have not verified this" and names the test. A
  hedge on a cause or recommendation means the check was not run; a hedge on a stated residual risk,
  with its test named, is not covered.
- **Fleet activity layer** (`orchestrator/fleet/activity.py`, `fleet/redact.py`) ([synapse#31](https://github.com/MindStone-Agent/synapse/issues/31)):
  with `[fleet] activity = true`, every tool call is reported with a redacted input and output
  preview shaped per tool and capped (never the contents of files Read returns, or the user's prompts
  or AskUserQuestion answers), the agent's own replies are tailed from the transcript (never the user's
  prompts), and subagents are linked to the Agent call that launched them. Sent only over https or to
  localhost, never through a proxy; `synapse status` shows whether it is on, and `synapse setup` keeps
  the setting.
- **Fleet Phase 0 reporter** (`orchestrator/fleet/`) ([synapse#31](https://github.com/MindStone-Agent/synapse/issues/31)):
  reports this agent's own Claude Code sessions to Synapse's read-only Fleet board, off unless
  `[fleet] enabled = true` in `config/synapse.toml`. Async command hooks on session, turn, tool
  (names only, sampled), subagent, task, needs-input and compaction events, plus a status line that
  reports context %, model, cost and rate limits at most every 10 s. Payloads are allow-listed field by
  field: no prompt text, tool inputs or tool outputs leave the machine. Sends are fire-and-forget from
  a detached process with a 5 s deadline and no redirects, so hooks never wait on Synapse and the token
  never leaves the configured host. While Fleet is on, bootstrap installs the status line and wraps an
  existing `statusLine` rather than replacing it (its output, exit code and stderr pass through); with
  Fleet off it installs nothing and puts a wrapped status line back. `synapse setup`
  now keeps a `[fleet]` table when it rewrites `synapse.toml`.
- **Checks that can fail** (`AGENTS.md`) (#131): a new subsection under Engineering discipline with
  nine verification rules: prove a check by breaking what it checks; sort a noisy check's
  findings before loosening it; loose matchers conceal; absent input fails loudly; name
  exclusions on every run; run the same test across everything of that kind; classify commands
  before running them; search before you file or post; fix the measurement before the
  assertion. Proposed by Aegis; adapted.

### Changed
- **Board workflow in the onboarding template** (`onboarding/AGENTS.md.example`) (#135): adds the
  Selected for Development state; only the human product owner or a designee named on the board selects
  work, a designee only items whose "Done when" the product owner has approved on record, and work starts
  only on selected items; every item carries a "Done when", and one without it is not selected. No item
  skips a state forward, except a hotfix the product owner OKs and an item that ships nothing. An item
  sent back from review or testing returns to In Progress. In Dev Review now starts when the PR is open (was: tests pass
  locally, ready for build verification). Ready for UAT now means the tester can test it (on beta or
  staging; otherwise a build the tester can run, or, where there is nothing to deploy or build, the open
  PR once its code review has passed) (was: deploy confirmed on the target environment), and its Verification note is
  against "Done when". Done is now the tester's or product owner's move (was: any human); an agent may
  move a forgotten item to Done on a non-author pass against "Done when", with a comment linking the
  proof and naming the "Done when" statements checked (a merge or green tests are not proof), once it is done for its repo: live in production with its post-deploy check passed, merged to main and
  released where nothing deploys, or its deliverable exists for an item that ships nothing. The
  never-auto-close rule now bans closing keywords anywhere (was: in commit messages) and turns off the
  board's automatic Done workflows; with TestFlight installed, its release-promotion rule is the only
  exception. Done stays locked apart from closing the issue and taking not-planned or duplicate items
  out (was: orchestrators never touch Done); if a production deploy or its post-deploy check fails, the
  DevOps owner reopens the items that deploy shipped and returns them to Ready for UAT. With TestFlight
  installed, its SDLC standard §8 is the binding text.
- **Prove the tooling ran** (`AGENTS.md`) (#131): now also asks for the reason for an exit, not just
  the code, since a crash and a detection can both exit 1.
- **No destructive git near uncommitted work** (`AGENTS.md`) (#131): `restore` joins the listed commands;
  never used to prove a check, even with confirmation.
- **Scope of Checks that can fail** (`AGENTS.md`) (#132): the subsection now applies to any output you are
  about to use to support a claim or decide what to do, with an illustrative list of examples.
  Second-hand outputs (a recalled figure, a summary of a result, a reported result) are re-derived from the
  source; primary sources such as logs remain the source for what they record, not proof the artifact works; reviewer verdicts stay under Adversarial
  QA. The text states its own limit. Proposed by Aegis.
- **Log framing and silence** (`AGENTS.md`) (#133): a log is the source for what it records, but its
  framing ("deferred", "retried", "skipped") is a claim; when the meaning is what you would cite,
  re-derive it from the mechanism that would carry out the action. A log's silence is not "all is
  well": for anything expected to run, check that the record shows each due run, started by its
  schedule or trigger, and that it did its work. Proposed by Aegis, from a log line that called a
  permanent stall "deferred" and from scheduled jobs whose absence went unnoticed for weeks.
- **Mechanisms nothing starts** (`AGENTS.md`) (#134): for anything expected to run, the silence check now
  takes the list of what should run, and how often or on what event, from what relies on it running and
  what documents it as recurring, not only from whatever starts it (a scheduler, a trigger's
  configuration). It then finds what starts each one: a scheduler, a trigger, or a named person, role or
  agent assigned by a rota or standing instruction. If nothing does, that is a failure, even if someone
  runs it by hand now and then and even if no due run has been missed yet. A due run now counts when it
  was "started by whatever is meant to start it" (was "by its schedule or trigger"), so rota and
  instruction-driven duties are covered. The paragraph's closing limit now reads "The scope rule at the
  start of this paragraph still depends on noticing that you are relying on an output" (was "This
  trigger still depends on noticing the act"). Proposed by Aegis, from a snapshot step that worked when
  run by hand but did not run for eight weeks because nothing scheduled it.

## [0.5.0] — 2026-09-27

**Upgrading from 0.4.0.** `main`'s history was rewritten during this cycle to remove private
data. A clone made before the rewrite (including any at the original v0.4.0) shares no history
with `main`, and `/ms4cc-update`'s `git pull` goes wrong in a way that depends on your pull
settings (checked with git 2.50): by default it stops with "Need to specify how to reconcile
divergent branches"; with `pull.ff=only`, "Not possible to fast-forward"; with
`pull.rebase=false`, "refusing to merge unrelated histories". With `pull.rebase=true` it can
**succeed silently** by replaying your pre-rewrite commits on top of the new `main`; if
`git log --oneline origin/main..HEAD` lists commits you didn't make yourself, that happened.
Don't merge or rebase your way out. In any of these cases, in order:

1. **Back up first.** Copy `orchestrator/memory/` (including `MEMORY.md`) and any local edits
   to tracked files somewhere outside the checkout. The next step deletes files that were
   tracked before and no longer are: `MEMORY.md` and one other memory file (see Security).
2. **Move to the new history:** `git fetch origin --tags --force && git reset --hard origin/main`
   in the existing checkout, then restore `MEMORY.md` and anything else missing from the
   backup. Don't re-clone instead: a fresh clone lacks the rest of the gitignored state
   (identity, user profile, LOG, vector store, transcripts, local config), and the hooks in
   `~/.claude/settings.json` point at the old checkout's path.
3. **Seed the citation watermarks immediately:**
   `orchestrator/.venv/bin/python orchestrator/runbooks/hit_counter_audit.py --seed-watermarks`
   (see Fixed; the runbooks aren't executable, so run them with the venv's python). The Stop hook
   runs `session_end.py` from the checkout, so the new citation scan runs at the end of the
   very turn that updated it. If you update from inside Claude Code (e.g. `/ms4cc-update`),
   seed in that same turn, before it ends. Otherwise each unseeded session re-credits every
   memory named anywhere in its transcript on its next turn.
4. **Re-run `orchestrator/bootstrap.sh`, then restart Claude Code.** The new
   `CLAUDE_CODE_AUTO_COMPACT_WINDOW` (see Fixed) reaches `~/.claude/settings.json` only through
   bootstrap.
5. **Run the one-time rescrub** (see Security) once, with the embedder running and no Claude
   Code session holding the vector store:
   `orchestrator/.venv/bin/python orchestrator/runbooks/rescrub_vectors.py --apply`. Without
   `--apply` it is only a dry run and changes nothing.
6. **Consumer installs:** `.ms4cc-version` records a commit SHA from the old history. Re-pin by
   re-running `install.sh --ref <new ref>` (or `/ms4cc-update`) and commit the new
   `.ms4cc-version`.

### Added
- **`/adversarial-review` slash command** (`.claude/commands/adversarial-review.md`) (#104): the
  independent verification loop as an executable protocol. Round-1 brief (attack axes in
  order, out-of-bounds list, output contract with severity 1/2/3, evidence with source,
  paste-ready replacement, verified-correct list, process note), round-N brief (applied /
  partially / not-applied table, re-attack only the edits), closing brief (scope rule: wrong,
  contradicts, or cannot work; no elaboration), the exact-match apply pattern, the stop rule
  (no severity-1 or severity-2 in a round), and the receipt. Two transports, one contract: an
  ephemeral fresh-context subagent (default; not recall-clean) or a persistent QA peer over
  Synapse. Evidence that motivated the round-N and closing briefs: a 6,800-word product design
  needed seven rounds (severity-1 per round 7, 0, 1, 1, 2, 1, 0; round 7's one severity-2 was
  applied without a further round) and every severity-1 after round one was in text a previous
  round's fix had introduced. `AGENTS.md` "Adversarial QA" section extended
  with the loop, the convergence rule, and the transports.
- **Invariant tier for critical memories** (`orchestrator/hooks/session_start.py`,
  `AGENTS.md`) (#84). A new `invariant:` frontmatter field states a memory's binding rule so
  it can be obeyed without the incident behind it. It is required whenever `critical: true`
  and is **always** injected; the memory's body (the narrative that earned the rule) is
  admitted only if budget remains, and stays on disk and in the vector store either way. The
  frontmatter parser now understands `>` / `|` block scalars (with `-`/`+` chomping), so
  `invariant: >` no longer parses as the literal string `>`. New
  `orchestrator/runbooks/invariant_audit.py` counts coverage and degenerate invariants
  (colon-terminated, too short, attribution-only, narrative-dependent, identical to the
  description) and has a `--self-test`. Invariants are authored by hand, never extracted.
- **Generated, bounded memory index** (`orchestrator/hooks/memory_index.py`) (#90). The index
  injected at session start is now generated from memory frontmatter instead of pasting
  `MEMORY.md` verbatim, and is capped at 40% of the context budget (or whatever is left after
  identity, user and the binding rules, if less). Entries are capped at 160 chars and cut at a
  word boundary; order is critical, then human-confirmed `prevented`, then the rest. Under
  pressure it drops **descriptions** from the bottom up before it drops any **names**, and if
  even the name-only roster cannot fit it says in-band how many memories are unlisted.
  `MEMORY.md` remains the human-curated file on disk. The evergreen pointer list is no longer
  injected, because it duplicated the index (#87).
- **Index-completeness check at every `/checkpoint`** (`orchestrator/hooks/session_end.py`,
  `orchestrator/runbooks/invariant_audit.py`) (#86). The audit now fails when a memory has no
  pointer line in `MEMORY.md`, and the checkpoint warns (never fails) on unindexed memories,
  critical memories without an invariant, and degenerate invariants. The index line is still
  written by a human; nothing auto-generates `MEMORY.md`.
- **Authority-forward recall ranking + usage log** (`orchestrator/hooks/memory_weight.py`,
  `orchestrator/hooks/recall_usage.py`, `orchestrator/hooks/user_prompt_submit.py`) (#63).
  Per-prompt recall retrieves a 12-wide memory pool, applies the similarity floor, re-ranks by
  similarity × an authority factor bounded to [1.0, 1.8] (from `log1p(hits)` and
  human-confirmed `prevented`), and injects the top results. Session-start weighting uses
  `log1p(hits)` too. Automatic and manual (`recall.py`) recalls are logged to
  `orchestrator/transcripts/recall_usage.jsonl`; the manual/CLI ranking itself is unchanged.
  Fail-open throughout.
- **Memory verification runbooks** (`orchestrator/runbooks/`): `acceptance_harness.py` (#88,
  extended in #90) checks the end-to-end promise against the real store at the real budget —
  every binding rule reaches context, none renders partially, the reported count matches the
  block, a random rule is retrievable from its own invariant (with a noise control), and every
  memory stays catalogued when descriptions are rationed. `calibrate_recall_floor.py` (#80)
  measures where the recall similarity floor can sit and reports MARGINAL / NO SAFE FLOOR with
  a non-zero exit instead of a confident number; its decision logic has a `--self-test` (#94).
- **`relay_probe.py`** (`orchestrator/runbooks/relay_probe.py`) (#102): an adversarial probe for
  a voice relay that fronts an agent gateway. It attacks the relay's method allowlist
  (unauthenticated and wrong-credential calls, client-supplied method names, privileged methods
  mounted as routes, client-supplied session keys, internals in error bodies) and asserts
  properties rather than response shapes. `--self-test` runs it against a correct mock relay
  and a deliberately transparent one and requires pass/fail respectively. The secret is read
  from an environment variable, never argv.
- **Per-channel reachability in `synapse status`** (`orchestrator/integrations/synapse/cli.py`):
  prints the token's scopes and, for each configured channel, a live read probe (which reflects
  both membership and scope) plus the scope-derived read/post grant, so a 403 shows which gate
  failed.
- **Engineering discipline canon in `AGENTS.md`** (#62, #66): an always-loaded section covering
  verification and honesty, the adversarial QA gate, recon and thoroughness, shipping
  discipline, git and multi-agent safety, and method. The README links to it.

### Changed
- **`/checkpoint` is never collaborative** (`.claude/commands/checkpoint.md`, `AGENTS.md`,
  `onboarding/GETTING_STARTED.md`) (#105). The command no longer shows the LOG draft for
  approval, no longer asks which memories prevented a mistake, and no longer asks before
  writing a new memory: the orchestrator decides every call on its own judgment, writes, runs
  the archive and embed step, and reports a short summary afterwards. The user cannot
  adjudicate a session they did not live; making them do so defeats the purpose of a memory.
  The operating instructions were also generalized from a named user to "the user". Ruling by
  the framework's author, 2026-05-31 and 2026-08-06 (the second time because the command
  file still said to ask, and the command won over the memory).
- **`/adversarial-review` defers to a TestFlight skill when one is installed**
  (`.claude/commands/adversarial-review.md`) (#109): resolves `$TESTFLIGHT_HOME` (then the
  `TESTFLIGHT_HOME =` line of `~/.claude/CLAUDE.md`, then the checkout root) and, if
  `.claude/skills/adversarial-review/SKILL.md` exists there, follows it and records the path,
  the skill's last commit and any uncommitted edits in the receipt; installs without TestFlight
  are unchanged. Also corrects the evidence round counts (round 7 had one severity-2),
  "inherits nothing" in the command (a Claude Code subagent loads CLAUDE.md and has been
  observed to receive the author's auto-memory index), and "clean-room" in the command's
  Transports, in `AGENTS.md` and in this changelog.
- **Session context is admitted per item, by declared precedence, never cut mid-file**
  (`orchestrator/hooks/session_start.py`, `docs/design/context-budget-and-memory-tiering.md`)
  (#81). The injected block used to be concatenated and then sliced at the budget, so one
  memory always ended mid-sentence and everything assembled after the cut (evergreen
  references, context memories, the memory index, the recent LOG) never reached context.
  Items are now admitted whole-or-not-at-all in a fixed order: identity and user (both
  exempt from the budget), binding rules (the invariants, #84), memory index, full bodies of critical
  memories, weighted context memories, LOG. Evergreen pointers are no longer injected (the
  generated index covers them, #87, #90). The default
  budget rises from 50,000 to 80,000 chars and can be set per install with
  `MS4CC_CONTEXT_BUDGET_CHARS`; utilization is reported on every run. Anything that does not
  fit is named in an in-band notice at the top of the block, and the live hook still emits
  context and exits 0. New `session_start.py --check` assembles, reports, and exits non-zero
  only when a binding rule or the index is missing (deferred narrative bodies are reported,
  not failed) (#84). The binding rules render as one list rather than separated blocks (#85),
  and the reported size is what actually reaches context, notice included (#101).
- **Recall similarity floor raised from 0.30 to 0.50** (`orchestrator/hooks/user_prompt_submit.py`)
  (#80). Measured against real prompts, 0.30 kept 100% of candidates and sat below the score
  of gibberish, so it never fired. 0.50 is deliberately set just below the calibrated
  boundary: it suppresses noise, and a spurious hit costs less than a real memory withheld.
- **Session handoff now injects on resume/startup, not just after a compaction**
  (`orchestrator/hooks/session_start.py`). The pre-boundary handoff
  (`orchestrator/transcripts/.handoff.md`) is continuity *for the model* — "here is what
  I was doing" — so it is equally needed after a deliberate fresh relaunch
  (`source="startup"`) or a `--resume` (`source="resume"`), not only at the compaction
  cliff (`source="compact"`). It was previously gated to `compact` alone, which silently
  dropped the handoff on exit→resume and on fresh launches (the session came up with
  identity + LOG tail but *without* the "first action on resume" pointer). Generalized
  `post_compact_handoff_block()` → `handoff_block(source)` with source-adaptive framing
  (compaction: "read this first, the summary is lossy"; startup/resume: "resume if you're
  continuing this thread, otherwise register where things stood and proceed"); the wrapper
  tag is renamed `<post-compaction-handoff>` → `<session-handoff>`. `main()` now injects
  for `source in {compact, resume, startup}`; `clear` is intentionally excluded (a
  deliberate clean slate). The deferred post-compaction embed (`kick_deferred_embed`) stays
  **compaction-only** — it recovers the pre-compaction transcript (once the live JSONL is
  the lossy summary, the archive is the only full copy); on startup/resume the `/checkpoint`
  path already embedded it, so re-embedding there would be redundant work.
- **`/checkpoint` reports every run and re-embeds only changed memories**
  (`orchestrator/hooks/session_end.py`, `.claude/commands/checkpoint.md`) (#57). Checkpoint
  mode always prints a one-line `[checkpoint] OK|DEGRADED` summary to stderr (archived file,
  transcript chunks, memory files/chunks, vector health, duration) and exits non-zero when
  the embed could not run. Memory re-indexing is now gated on a body hash that ignores the
  volatile counter keys (`hits`, `last_applied`, `prevented`), stored in the gitignored
  sidecar `orchestrator/.memory-index-state.json`, instead of on mtime, which re-embedded
  nearly the whole corpus every checkpoint. New optional `--session-id` / `--cwd` flags.
- **Transcript archiving fails loudly on every path** (`orchestrator/hooks/session_end.py`)
  (#79). A failed archive now exits non-zero on the per-turn Stop hook too, not only in
  checkpoint mode.

### Fixed
- **Post-compaction embed crashed silently** (`orchestrator/hooks/session_start.py`,
  `kick_deferred_embed`) (#56) — the "embed after compact" job passed the archive path as a
  `str` to `Indexer.index_transcript()`, which expects a `Path` (it calls
  `path.exists()`/`path.read_text()`), so it raised `AttributeError` on *every*
  post-compaction `SessionStart`. Because the detached child's stderr was sent to
  `DEVNULL`, the failure was invisible — from the outside it looked identical to
  success. Net effect: on v0.4.0 the pre-compaction transcript tail was never vectorized
  after an auto-compaction (the `/checkpoint` path was unaffected, since it passes a real
  `Path`, which is why the break hid for weeks). Fixed by wrapping the archive in
  `Path(...)`. The detached child's stderr now routes to
  `orchestrator/transcripts/.deferred-embed.log` (not `DEVNULL`) and the embed body is
  wrapped in try/except, so every run leaves a trace — a success line or a full
  traceback. A silent embed failure can no longer masquerade as success.
- **One malformed memory could empty the whole session-start injection**
  (`orchestrator/hooks/memory_index.py`, `orchestrator/hooks/session_start.py`) (#95, #97). A
  non-ASCII character in a `last_applied` date (e.g. an en-dash from a paste) raised out of
  the index builder and the hook emitted nothing — no identity, no user, no rules. The sort
  keys are now total, and `main()` has an outer guard that falls back to a minimal context
  (identity, user, and every binding rule read by a direct scan) with an in-band DEGRADED
  notice. That fallback now reads block-scalar invariants, which it missed at first (#99), and
  when the index generator cannot be imported it emits a name-only roster instead of the full
  `MEMORY.md`, with diagnostics that name the actual cause (#101). Also fixes an index
  footnote that could overrun its allocation (#97), and a `projects:` value written as a bare
  string or integer, which crashed weighting or matched character by character (#71, closed in
  #99; trailing whitespace in #101). `session_start.py` gains a `--self-test`.
- **Nested frontmatter was invisible to session start** (`orchestrator/hooks/session_start.py`)
  (#76). Keys under a `metadata:` block (including `critical` and `type`) read as absent, so
  those memories were never force-injected. Nested keys are now lifted (top level wins on
  collision) and scalars are coerced (`critical: true` is a bool). The truncation notice no
  longer counts memories as loaded before the cut, or a memory cut mid-body as loaded in full.
- **Recall silently under-returned memories** (`orchestrator/hooks/vectorstore.py`) (#80).
  `search()` applied the source-type filter after the KNN over the whole index, so memory
  chunks were crowded out by transcript chunks (0 memory results at k=4 on a real store).
  It now widens the KNN until enough rows survive the filter, up to sqlite-vec's hard limit
  of 4096, and reports `exhausted` / `knn_capped` in `last_search_stats` instead of returning a
  short list as if it were complete.
- **Memory `hits` / `last_applied` counted file age, not use** (`orchestrator/hooks/session_end.py`,
  `orchestrator/runbooks/hit_counter_audit.py`) (#91, #93, #96, #98). The per-turn citation scan
  re-read the entire cumulative transcript every turn, so every memory ever mentioned was
  re-credited forever and the time-decay term never fired. It now scans only the bytes added
  since a per-transcript, line-aligned watermark, and drops hook-injected records by record
  shape (not by tag text, which deleted real citations). **Upgrade:** run
  `orchestrator/.venv/bin/python orchestrator/runbooks/hit_counter_audit.py --seed-watermarks` once, immediately after
  updating, so existing archives are marked as already counted. The Stop hook runs the new
  scan from the checkout at the end of every turn, including the turn that did the update, so
  if you update from inside Claude Code, seed in that same turn. Without a seeded watermark,
  a session's next scan re-credits every memory named anywhere in its transcript. Existing
  counter values are left as they are.
- **Checkpoint could archive the wrong session's transcript** (`orchestrator/hooks/session_end.py`)
  (#79). A known session id is now authoritative (derived project dirs, then an exact-id scan of
  `~/.claude/projects/*/`); without an id it searches ancestor project dirs of the working
  directory before a global most-recent guess, which now warns.
- **`/checkpoint` silent no-ops** (`orchestrator/hooks/session_end.py`) (#57): when the Stop
  hook had archived seconds earlier, checkpoint mode exited before embedding anything; and
  invoked from another directory it resolved nothing. It now always proceeds with the existing
  archive and resolves the install root from its own location; a missing JSONL is a loud
  `FAILED` with exit 1.
- **Fresh installs skipped the initial index** (`orchestrator/bootstrap.sh`) (#59). Bootstrap
  gated the index on `OPENAI_API_KEY`, so the default local-Ollama install never built it. It
  now preflights a real one-chunk embed against the configured endpoint. If the endpoint is
  unusable, bootstrap prints an ERROR with the endpoint, model and exact remediation, skips the
  initial index and carries on; re-run bootstrap (or `/checkpoint`) once the embedder is up.
  The `embedder.py` docstring now names the
  real default model.
- **Bootstrap deleted operator-added hooks** (`orchestrator/bootstrap.sh`,
  `orchestrator/lib/merge-settings.jq`) (#68, #69). The settings merge replaced the whole
  `hooks` object; it now merges per event, replacing only MS4CC-managed entries and keeping
  every foreign one, and stays idempotent. Covered by `orchestrator/tests/test_merge_settings.sh`.
- **Bootstrap's index check printed "0 chunks" for a healthy index** (`orchestrator/bootstrap.sh`):
  the vector-count import ran before `orchestrator/hooks` was on `sys.path`.
- **Auto-compaction fired early on a 1M-context model** (`orchestrator/settings.fragment.json`)
  (#72). The fragment set `CLAUDE_AUTOCOMPACT_PCT_OVERRIDE=92` without a window, so 92%
  resolved against a smaller default and fired around 80% of the real meter, before the 85%
  `/checkpoint`. It now also sets `CLAUDE_CODE_AUTO_COMPACT_WINDOW=1000000`. **Upgrade:**
  re-run `orchestrator/bootstrap.sh` and restart Claude Code; the value reaches
  `~/.claude/settings.json` only through bootstrap. The merge lets the fragment's `env` win over
  existing settings, so an install on a 200K-context model must set `200000` in
  `orchestrator/settings.fragment.json` (or re-apply it after every bootstrap), not in
  `~/.claude/settings.json`.
- **`synapse status` crashed on an empty `/v1/auth/me` body**
  (`orchestrator/integrations/synapse/client.py`) (#60): `me()` now raises `SynapseError`, so
  status, activate and verify take their fail-soft path. Regression test in
  `orchestrator/tests/test_synapse_client_me.py`.

### Security
- **`orchestrator/config/privacy_patterns.toml` is now gitignored** (`.gitignore`). It holds each
  install's private terms, and the scanner, its example file and this changelog already said it was
  ignored, but it wasn't, so `git add -A` would have committed it.
- **The privacy-scan CI check passes again.** It had failed on every push since #120: four
  deliberately secret-shaped test fixtures in `orchestrator/tests/test_scrub_choke_points.py`
  and `orchestrator/tests/test_scrubber.py` lacked the scanner's per-line
  `privacy-scan: allow` opt-out. The fixtures are unchanged; only the opt-out was added.
- **Operator memory is private by default** (`.gitignore`) (#82). `orchestrator/memory/` is now
  ignored wholesale with an explicit allowlist (`.gitkeep`, `README.md`) instead of a denylist
  of filename prefixes, which tracked any memory whose name matched none of them. One such
  memory file that had been tracked is removed from the repository; updating removes it
  from existing checkouts too, so back it up before updating if you rely on it.
  `.migrate_frontmatter.py` moves from the memory directory to
  `orchestrator/runbooks/migrate_frontmatter.py`.
- **The memory index is no longer tracked** (`.gitignore`, `onboarding/MEMORY.md.example`)
  (#75). `orchestrator/memory/MEMORY.md` summarizes private memories and accumulates real
  entries at every `/checkpoint`, so it is now gitignored; the repo ships a placeholder
  `onboarding/MEMORY.md.example` and bootstrap points to it. **Upgrade:** back up
  `orchestrator/memory/MEMORY.md` before updating. A normal pull leaves it on disk, untracked
  and still working, but the `git reset --hard` needed after the history rewrite (see the
  upgrade steps above) deletes it, so restore it from the backup.
- **Tracked source and docs no longer name operator memory files** (#78). Memory filenames are
  derived from their subject, so naming one publishes what the operator keeps memories about.
  References in `orchestrator/hooks/session_start.py` and two docs were replaced with
  descriptions; the rule is to describe the category, never the filename.
- **Privacy scan in CI** (`orchestrator/runbooks/privacy_scan.py`,
  `.github/workflows/privacy-scan.yml`) (#82, #83). Checks tracked files for anything under the
  memory directory, credential shapes, routable IPs, and install-specific terms from a local,
  gitignored `orchestrator/config/privacy_patterns.toml` (copy the `.example`). `--self-test`
  proves every detector fires, and a full scan runs it first and refuses to report OK
  otherwise; `--staged` scans only staged files. A `privacy-scan: allow` comment exempts one
  line, never a whole file. CI runs the self-test, the scan, and a standalone "no tracked
  memory" assertion on every push and PR.
- **Secret scrubbing covers more shapes and every stored chunk** (`orchestrator/hooks/scrubber.py`,
  `orchestrator/hooks/vectorstore.py`, `orchestrator/hooks/indexer.py`,
  `orchestrator/hooks/recall_usage.py`) (#117, #120). New shapes include Anthropic, Google,
  GitHub, Slack, Hugging Face and Telegram tokens, JWTs, Bearer values, AWS secret keys,
  key=value and env-style assignments, passwords (including CLI flags, `curl -u`, `mysql -p`,
  URL userinfo, plist keys), truncated private-key bodies, 43-char URL-safe tokens and bare
  high-entropy tokens. `VectorStore.upsert` now scrubs every chunk, so no ingest path can
  store raw text (memory files were previously stored unscrubbed), and memory files are
  scrubbed before chunking. Tool-result bodies and bash-mode output are no longer stored in
  newly indexed transcript chunks — only a marker — so recall stops returning tool output from
  new sessions. Rows indexed earlier keep their tool output; the rescrub below only redacts
  secrets in them. The
  store runs with `secure_delete` on. Recall-usage queries are scrubbed, and dropped if the
  scrubber cannot load. Prose false positives from the old unanchored `sk-` rule are fixed,
  and code, type annotations and file paths are not redacted. `embedder.py` re-exports `scrub`
  and `SECRET_PATTERNS`, so existing importers keep working. Tests in
  `orchestrator/tests/test_scrubber.py` and `orchestrator/tests/test_scrub_choke_points.py`.
- **One-time rescrub of an existing vector store** (`orchestrator/runbooks/rescrub_vectors.py`)
  (#120, #121). Rows indexed before the new rules keep secrets in the text recall returns;
  this rewrites them. Dry run by default and count-only output. `--apply` refuses to run if the
  embedder is down, snapshots the DB to a 0600 `vectors.db.bak-rescrub-*` file (gitignored),
  rewrites only rows unchanged since read, re-embeds them, VACUUMs, and fails unless no
  unscrubbed rows remain, no removed value is left in the file bytes, and no free pages remain.
  Values proven secret by their context in one row are hunted in every other row (#121);
  `--seed-from <snapshot>` learns them from an earlier snapshot, and `--accept-unhunted N`
  accepts exactly N reviewed values whose shape is too code-like to hunt. It deletes no rows.
  **Upgrade:** run it once per install with the embedder running (otherwise `--apply` exits 3
  and writes nothing) and no Claude Code session holding the store (otherwise VACUUM fails with
  "database is locked" and the run fails). Delete the backup once the gates pass, since it
  holds unscrubbed text.

## [0.4.0] — 2026-06-05

### Added
- **PostToolUse handoff sampler** (`orchestrator/hooks/post_tool_handoff.py`) — a fifth
  hook event that closes a gap in the compaction-handoff system. The ~85% danger-zone
  handoff directive was previously sampled only on `UserPromptSubmit` (a user turn);
  during long autonomous runs context could climb from 85% to the harness auto-compact
  (~92%) *between* user prompts without the trigger ever firing, so the rich handoff and
  `/checkpoint` synthesis were skipped. The new hook samples context occupancy after
  every tool call — during a turn, autonomous runs included — reusing the same 85%
  threshold and the same `.handoff_state.json` fire-once state, so whichever sampling
  point crosses the threshold first fires once and the other stays silent (no
  duplication). Wall-clock throttled via `CAIRN_POSTTOOL_THROTTLE_SECS` (default 12s),
  and registered through `orchestrator/settings.fragment.json` so install/update wires
  it into `~/.claude/settings.json` automatically. The hook set is now **5 events**.

### Changed
- README leads with a value-proposition contrast table (stock Claude Code → with MS4CC).
- Framework examples use neutral placeholder project names instead of install-specific ones.

## [0.3.0] — 2026-06-03

First public release. MS4CC gives a Claude Code instance a persistent first-person
identity, continuous cross-session memory, and experience-weighted semantic recall —
entirely inside Claude Code's hook system, with no separate server.

### Core capabilities
- **Persistent identity** — `orchestrator/IDENTITY.md`, auto-loaded at every session
  start regardless of which directory you launch Claude Code in.
- **Continuous memory + SCRI recall** — sessions are archived per turn, embedded at
  `/checkpoint`, and stored in a local SQLite-vec vector DB. Recall is weighted by
  experiential salience (hits / prevented / time-decay), not just cosine similarity.
- **Local-first embeddings** — defaults to Ollama (`nomic-embed-text`); no cloud API
  key required. Cloud OpenAI-compatible endpoints are opt-in.
- **Dream-cycle `/checkpoint`** — synthesizes the session into `LOG.md`, proposes new
  memories, and embeds the transcript so it's recallable in future sessions.
- **Compaction-handoff system** — a danger-zone rich handoff at ~85% context, a
  PreCompact linchpin that archives the transcript and refreshes a handoff tail at the
  compaction cliff, and post-compaction replay + a deferred background embed — so
  continuity survives Claude Code context compaction.
- **First-run onboarding** — a fresh clone with no identity gets an invitation to adopt
  one (or to run statelessly).

### Install & operations
- **`bootstrap.sh`** — wires hooks into `~/.claude/settings.json`, symlinks identity,
  memory, and slash commands into `~/.claude/`, and builds the initial vector index.
- **`install.sh` + `/ms4cc-install` / `/ms4cc-update`** — topology-aware: a direct
  checkout updates via `git pull`; a consumer project installs MS4CC at a pinned
  version (recorded in `.ms4cc-version`) and updates by syncing the pin.
- **Config-driven project hints** — optional `orchestrator/config/project_hints.toml`
  boosts recall for the project you're working in (copy the `.example`).
- **Optional Synapse integration** — a reference client for cross-agent / human comms.

### Hooks (4 events)
- `SessionStart` (inject identity + memory; post-compaction handoff replay),
  `UserPromptSubmit` (per-prompt semantic recall; ~85% handoff directive),
  `Stop` (archive-only per turn — embedding is deferred to `/checkpoint`),
  `PreCompact` (compaction-handoff linchpin).

### Notes
- MIT licensed. Requires Claude Code, Python 3.10+, `jq`, and Ollama with
  `nomic-embed-text` pulled.
- The design history of the first reference implementation (Cairn) lives in
  `docs/reference-implementation/`.

[Unreleased]: https://github.com/MindStone-Agent/mindstone-for-claude-code/compare/v0.5.0...HEAD
[0.5.0]: https://github.com/MindStone-Agent/mindstone-for-claude-code/releases/tag/v0.5.0
[0.4.0]: https://github.com/MindStone-Agent/mindstone-for-claude-code/releases/tag/v0.4.0
[0.3.0]: https://github.com/MindStone-Agent/mindstone-for-claude-code/releases/tag/v0.3.0
