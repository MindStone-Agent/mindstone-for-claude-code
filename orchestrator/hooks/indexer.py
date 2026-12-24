"""Chunker and indexer for memory files (markdown) and session transcripts (JSONL).

Takes the raw source material, splits it into embedding-friendly chunks,
calls the embedder, and writes to the vector store.

Usage:
    from indexer import Indexer
    idx = Indexer(store, embedder)

    # Memory file
    n = idx.index_memory_file(Path("orchestrator/memory/project_example.md"))

    # Transcript
    n = idx.index_transcript(Path("orchestrator/transcripts/<uuid>.jsonl"))

    # Bulk backfill
    idx.backfill_all(memory_dir, transcripts_dir)
"""

from __future__ import annotations

import json
import re
import sys
import time
from pathlib import Path

from embedder import Embedder, is_failed_vector, scrub
from textclean import read_user_text
try:
    from embedder import SAFE_INPUT_CHARS as _SAFE_INPUT_CHARS
except ImportError:  # older embedder build without the constant
    _SAFE_INPUT_CHARS = 2400
from vectorstore import Chunk, VectorStore, no_lone_surrogates

# ---------------------------------------------------------------------------
# Chunk sizing
# ---------------------------------------------------------------------------

# The hard cap is the ACTIVE embedder's safe input ceiling (SAFE_INPUT_CHARS),
# so the chunker stays correct across embedder builds (nomic ~2400 / OpenAI
# ~24000) WITHOUT this file diverging between a consumer install and the MS4CC repo.
# Every assembled chunk — its header AND body — is guaranteed <= MAX_CHUNK_CHARS,
# which keeps it under the model's token ceiling at any tokenization density.
# (Before 2026-05-29 this was a flat 4000 "~1000 tokens" assuming ~4 chars/token;
# dense transcript content is ~1.5 chars/token, so 4000-char chunks hit ~2700
# tokens and 400'd against nomic's real 2048 ceiling — silently killing a month
# of transcript vectorization. See project_scri_vectorization_failure_2026-05-21.)
MAX_CHUNK_CHARS = _SAFE_INPUT_CHARS                          # hard cap (header + body)
TARGET_CHUNK_CHARS = max(800, int(_SAFE_INPUT_CHARS * 0.6))  # soft packing target
MIN_CHUNK_CHARS = 200                                        # below this, merge with neighbor
# Transcript chunks embedded and saved per batch (MS4CC#153): a stopped run keeps every saved batch.
SAVE_BATCH = 500


def _hard_split(text: str, limit: int) -> list[str]:
    """Split `text` into pieces each <= `limit` chars.

    Prefers line boundaries; a single line longer than `limit` is cut into
    fixed char windows. Guarantees every returned piece is <= limit regardless
    of whether the text has paragraph/line structure — the failure mode that let
    a 15.5K-char blank-line-free MEMORY.md index become one un-splittable chunk.
    """
    limit = max(1, limit)
    if len(text) <= limit:
        return [text]
    pieces: list[str] = []
    buf = ""
    for line in text.split("\n"):
        if len(line) > limit:
            if buf:
                pieces.append(buf)
                buf = ""
            for j in range(0, len(line), limit):
                pieces.append(line[j:j + limit])
            continue
        candidate = (buf + "\n" + line) if buf else line
        if len(candidate) > limit:
            pieces.append(buf)
            buf = line
        else:
            buf = candidate
    if buf:
        pieces.append(buf)
    return pieces

# ---------------------------------------------------------------------------
# Markdown chunker
# ---------------------------------------------------------------------------

def _strip_frontmatter(text: str) -> tuple[str, str]:
    """Separate frontmatter from body. Returns (frontmatter_text, body_text)."""
    if not text.startswith("---\n"):
        return "", text
    m = re.match(r"---\n(.*?)\n---\n(.*)", text, re.DOTALL)
    if not m:
        return "", text
    return m.group(1), m.group(2)

def chunk_markdown(text: str, source_path: str) -> list[Chunk]:
    """Split a markdown file into chunks bounded by headers or length.

    Strategy:
    - Frontmatter is prepended as context to every chunk from this file
      (helps the embedder know what file/topic this chunk belongs to).
    - Split on `## ` level-2 headers as primary chunk boundaries.
    - Within a section, if the text exceeds MAX_CHUNK_CHARS, split on paragraphs.
    - Merge very short sections with their neighbor.
    """
    fm_text, body = _strip_frontmatter(text)

    # A small header describing the file — prepended to every chunk.
    file_header = f"[File: {source_path}]"
    if fm_text:
        # Pull name/description from frontmatter as a helpful context line.
        name_match = re.search(r"^name:\s*(.+)$", fm_text, re.MULTILINE)
        desc_match = re.search(r"^description:\s*(.+)$", fm_text, re.MULTILINE)
        if name_match:
            file_header += f"\n[Name: {name_match.group(1).strip()}]"
        if desc_match:
            file_header += f"\n[Description: {desc_match.group(1).strip()}]"

    # Split on level-2 headers, preserving them.
    lines = body.split("\n")
    sections: list[tuple[int, list[str]]] = []  # (start_line, lines)
    current_start = 1
    current: list[str] = []
    for i, line in enumerate(lines):
        # Level-2 header starts a new section (except the first)
        if line.startswith("## ") and current:
            sections.append((current_start, current))
            current = [line]
            current_start = i + 1
        else:
            current.append(line)
    if current:
        sections.append((current_start, current))

    # If no level-2 headers at all, just chunk by length
    if len(sections) == 1 and not any(l.startswith("## ") for l in sections[0][1]):
        return _chunk_by_length(body, source_path, file_header, start_line=1)

    # Merge small sections
    merged: list[tuple[int, list[str]]] = []
    for start, sect_lines in sections:
        joined = "\n".join(sect_lines)
        if merged and len(joined) < MIN_CHUNK_CHARS:
            # Merge with previous
            prev_start, prev_lines = merged[-1]
            merged[-1] = (prev_start, prev_lines + sect_lines)
        else:
            merged.append((start, sect_lines))

    # Split too-large sections by length within the section. The threshold
    # accounts for the file_header prepended to every chunk, so the ASSEMBLED
    # chunk text (header + body) stays <= MAX_CHUNK_CHARS.
    section_body_limit = max(256, MAX_CHUNK_CHARS - len(file_header) - 2)
    chunks: list[Chunk] = []
    for start, sect_lines in merged:
        text_section = "\n".join(sect_lines)
        if len(text_section) <= section_body_limit:
            chunk_text = f"{file_header}\n\n{text_section}"
            chunks.append(Chunk(
                source_type="memory",
                source_path=source_path,
                start_line=start,
                end_line=start + len(sect_lines) - 1,
                text=chunk_text,
            ))
        else:
            chunks.extend(_chunk_by_length(text_section, source_path, file_header, start_line=start))

    return chunks

def _chunk_by_length(text: str, source_path: str, header: str, start_line: int = 1) -> list[Chunk]:
    """Split by paragraphs, packing into chunks whose assembled text (header +
    body) stays <= MAX_CHUNK_CHARS. Paragraphs longer than the body budget are
    hard-split (line, then char window) so no structureless block can produce an
    over-ceiling chunk."""
    body_limit = max(256, MAX_CHUNK_CHARS - len(header) - 2)
    pack_target = min(TARGET_CHUNK_CHARS, body_limit)

    paragraphs: list[str] = []
    for p in re.split(r"\n\s*\n", text):
        paragraphs.extend(_hard_split(p, body_limit) if len(p) > body_limit else [p])

    chunks: list[Chunk] = []
    buf: list[str] = []
    buf_len = 0
    buf_start_offset = 0
    offset = 0  # line offset within `text`

    def flush():
        nonlocal buf, buf_len
        if not buf:
            return
        body = "\n\n".join(buf).strip()
        if not body:
            buf = []
            buf_len = 0
            return
        chunk_text = f"{header}\n\n{body}"
        # Rough line count
        lines_in_chunk = chunk_text.count("\n") + 1
        chunks.append(Chunk(
            source_type="memory",
            source_path=source_path,
            start_line=start_line + buf_start_offset,
            end_line=start_line + buf_start_offset + lines_in_chunk - 1,
            text=chunk_text,
        ))
        buf = []
        buf_len = 0

    for p in paragraphs:
        p_len = len(p)
        if buf and buf_len + p_len > pack_target:
            flush()
            buf_start_offset = offset
        buf.append(p)
        buf_len += p_len + 2  # +2 for double-newline separator
        offset += p.count("\n") + 2
    flush()
    return chunks

# ---------------------------------------------------------------------------
# Transcript chunker (JSONL from Claude Code sessions)
# ---------------------------------------------------------------------------

def chunk_transcript(jsonl_text: str, source_path: str, start_line_offset: int = 0,
                     strip_harness: bool = True) -> list[Chunk]:
    """Split a Claude Code session JSONL into conversational chunks.

    Each line in the JSONL is a message with a role (user/assistant/system).
    We group consecutive user+assistant pairs into chunks, respecting size caps.

    The text of each chunk is formatted as:
        [SESSION TRANSCRIPT — turns M-N]
        [user]: <content>
        [assistant]: <content>
        ...

    Tool calls/results are included but summarized (the raw JSON bodies
    can get huge and aren't always useful for semantic recall).

    `start_line_offset` lets the caller chunk only the *tail* of a transcript
    (the lines after an already-embedded prefix) while keeping the recorded
    start_line/end_line ABSOLUTE within the full file. When chunking the tail,
    pass the tail text plus the number of lines that precede it; line numbers
    become `start_line_offset + i + 1`. This is the basis for incremental
    transcript indexing (only new turns get embedded each checkpoint).

    `strip_harness=False` chunks a user turn's text as it came, as indexing did before
    #176; only the re-strip (#177) uses it, to confirm that a stored chunk is what this
    chunker made before it replaces that chunk.
    """
    turns: list[dict] = []
    for i, line in enumerate(jsonl_text.split("\n")):
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        turn = _extract_turn(obj, line_num=start_line_offset + i + 1, strip_harness=strip_harness)
        if turn:
            turns.append(turn)

    if not turns:
        return []

    # Reserve room for the per-chunk header so the ASSEMBLED chunk text (header +
    # role-prefixed lines) stays <= MAX_CHUNK_CHARS. Long turns (tool dumps) are
    # SPLIT across lines/chunks rather than truncated, so no texture is lost and
    # no single dense chunk can exceed the embedder's token ceiling.
    header_reserve = len(source_path) + 80
    body_limit = max(256, MAX_CHUNK_CHARS - header_reserve)
    pack_target = min(TARGET_CHUNK_CHARS, body_limit)

    # Flatten turns into role-prefixed lines, hard-splitting any line that alone
    # exceeds the body budget. Each line keeps its source line_num so the chunk
    # still maps back to the transcript.
    lines: list[tuple[int, str]] = []
    for t in turns:
        prefix = f"[{t['role']}]: "
        avail = max(128, body_limit - len(prefix))
        for k, piece in enumerate(_hard_split(t["content"], avail)):
            tag = prefix if k == 0 else f"[{t['role']} cont.]: "
            lines.append((t["line_num"], tag + piece))

    chunks: list[Chunk] = []
    buf: list[tuple[int, str]] = []
    buf_len = 0

    def flush():
        nonlocal buf, buf_len
        if not buf:
            return
        first_line = buf[0][0]
        last_line = buf[-1][0]
        header = f"[Session transcript chunk — source: {source_path}, turns {first_line}-{last_line}]"
        chunk_text = header + "\n" + "\n".join(x[1] for x in buf)
        chunks.append(Chunk(
            source_type="transcript",
            source_path=source_path,
            start_line=first_line,
            end_line=last_line,
            text=chunk_text,
            metadata={"turn_count": len(buf)},
        ))
        buf = []
        buf_len = 0

    for ln, txt in lines:
        add = len(txt) + 1
        if buf and buf_len + add > pack_target:
            flush()
        buf.append((ln, txt))
        buf_len += add

    flush()
    for c in chunks:  # before embedding: a lone surrogate fails the embedder and SQLite
        c.text = no_lone_surrogates(c.text)
    return chunks

_BASH_OUTPUT = re.compile(r"<(bash-stdout|bash-stderr|local-command-stdout)>[\s\S]*?</\1>")

# Harness text in a user turn (#175): background-task notices, system reminders, slash-command
# wrappers and hook output arrive as user turns but are the harness speaking; on Hearth's store
# they dominated 20% of transcript chunks. Each closed block is indexed as one marker line: a
# notice keeps its summary, a command its name and arguments. A block is a closing tag and the
# nearest opening tag before it, so a tag a person typed (unclosed, or before a real block) stays
# as typed with the words around it. A peer session's message is never changed, and neither is an
# assistant turn. Blocks are found with str.find, not regexes, in one pass: once a closing tag is
# missing after some point, no later opening tag has one either, so it is never searched again.
_MARKER_CAP = 160
_PEER_TAGS = ("cross-session-message", "agent-message")
_COMMAND_TAG = re.compile(r"<(command-message|command-name|command-args)>")
_COMMAND_GAP = re.compile(r"[ \t]*\n?[ \t]*")  # an older format indents each tag on its own line


def _one_line(text: str, cap: int = _MARKER_CAP) -> str:
    s = " ".join(text.split())
    return s if len(s) <= cap else s[: cap - 1] + "…"


def _blocks(text: str, opener: str, close: str):
    """(start, body start, body end, end) of each `close` and the nearest `opener` before it."""
    pos = 0
    while (i := text.find(opener, pos)) >= 0:
        j = text.find(close, i + len(opener))
        if j < 0:
            return
        i = text.rfind(opener, i, j)  # an earlier opener with no close of its own stays as typed
        yield i, i + len(opener), j, j + len(close)
        pos = j + len(close)


def _sub_blocks(text: str, tag: str, repl) -> str:
    out, pos = [], 0
    for start, b0, b1, end in _blocks(text, f"<{tag}>", f"</{tag}>"):
        out += [text[pos:start], repl(text[b0:b1])]
        pos = end
    out.append(text[pos:])
    return "".join(out)


def _notice_marker(body: str) -> str:
    summary = next(_blocks(body, "<summary>", "</summary>"), None)
    words = _one_line(body[summary[1]:summary[2]]) if summary else ""
    return f"[task notice: {words}]" if words else "[task notice]"


def _strip_commands(text: str) -> str:
    """A run of command-message/-name/-args blocks becomes [command: <name> <args>]."""
    closes: dict[str, int] = {}  # each tag's next closing tag at or after the last search; -1: none left

    def close_after(tag: str, start: int) -> int:
        c = closes.get(tag)
        if c is None or 0 <= c < start:
            c = closes[tag] = text.find(f"</{tag}>", start)
        return c

    out, pos, scan = [], 0, 0
    while (i := text.find("<command-", scan)) >= 0:
        j, words, found, jump = i, [], False, i + 1
        while m := _COMMAND_TAG.match(text, j):
            tag = m.group(1)
            k = close_after(tag, m.end())
            if k < 0:
                break
            nearer = text.rfind(f"<{tag}>", m.end(), k)
            if nearer >= 0:  # this opener is typed text: a later one owns the close
                jump = nearer
                break
            if tag != "command-message":
                words.append(text[m.end():k])
            j = _COMMAND_GAP.match(text, k + len(tag) + 3).end()
            found = True
        if not found:
            scan = jump
            continue
        line = _one_line(" ".join(words))
        out += [text[pos:i], f"[command: {line}]\n" if line else "[command]\n"]
        pos = scan = j
    out.append(text[pos:])
    return "".join(out)


def _strip_segment(text: str) -> str:
    text = _sub_blocks(text, "task-notification", _notice_marker)
    text = _sub_blocks(text, "system-reminder", lambda _: "[system reminder]")
    text = _sub_blocks(text, "user-prompt-submit-hook", lambda _: "[hook output]")
    return _strip_commands(text)


def _peer_messages(text: str):
    """(start, end) of each peer session's message, <cross-session-message ...> or
    <agent-message ...> (Claude Code has used both), up to its own closing tag."""
    nxt = {t: -2 for t in _PEER_TAGS}  # each tag's next opener at or after pos; -2 unknown, -1 none left
    pos = 0
    while True:
        for t in _PEER_TAGS:
            if nxt[t] != -1 and nxt[t] < pos:
                nxt[t] = text.find(f"<{t}", pos)
        live = [(i, t) for t, i in nxt.items() if i >= 0]
        if not live:
            return
        i, t = min(live)
        after = i + len(t) + 1
        if text[after:after + 1] not in (">", " ", "\t", "\n", "\r"):
            pos = i + 1
            continue
        j = text.find(f"</{t}>", after)
        if j < 0:
            nxt[t] = -1  # no closing tag after here, so none after any later opener either
            pos = i + 1
            continue
        yield i, j + len(t) + 3
        pos = j + len(t) + 3


def _strip_harness_text(content: str) -> str:
    """A user turn's harness blocks as marker lines; peer messages inside it as they came."""
    out, pos = [], 0
    for start, end in _peer_messages(content):
        out += [_strip_segment(content[pos:start]), content[start:end]]
        pos = end
    out.append(_strip_segment(content[pos:]))
    return "".join(out)


def _meta_text(content: str) -> str:
    """An isMeta user line is the harness (an expanded skill, a re-invocation note), except a
    peer session's message, which arrives the same way: keep the message, else one marker line."""
    peers = [content[a:b] for a, b in _peer_messages(content)]
    if peers:
        return "\n".join(peers)
    first = next((ln for ln in content.splitlines() if ln.strip()), "")
    return f"[harness text: {_one_line(first, 80)}]" if first else ""


def _extract_turn(obj: dict, line_num: int, strip_harness: bool = True) -> dict | None:
    """Flatten a Claude Code transcript line into {role, content, line_num}."""
    # Claude Code JSONL format varies by version. Try common shapes.
    role = None
    content_parts: list[str] = []

    # Shape 1: {"type": "user"|"assistant", "message": {"role": ..., "content": [...]}}
    if "message" in obj and isinstance(obj["message"], dict):
        msg = obj["message"]
        role = msg.get("role")
        c = msg.get("content")
        if isinstance(c, str):
            content_parts.append(c)
        elif isinstance(c, list):
            for item in c:
                if isinstance(item, dict):
                    if item.get("type") == "text":
                        content_parts.append(item.get("text", ""))
                    elif item.get("type") == "thinking":
                        content_parts.append(f"[thinking]: {item.get('thinking', '')}")
                    elif item.get("type") == "tool_use":
                        name = item.get("name", "?")
                        content_parts.append(f"[tool-call: {name}]")
                    elif item.get("type") == "tool_result":
                        # Marker only, never the body: tool output is where
                        # pasted configs, plist dumps and env files arrive
                        # (MS4CC#117). The model's own reply carries what
                        # mattered about the result.
                        content_parts.append("[tool-result]")

    # Shape 2: {"role": ..., "content": ...}
    elif "role" in obj:
        role = obj["role"]
        c = obj.get("content")
        if isinstance(c, str):
            content_parts.append(c)
        elif isinstance(c, list):
            for item in c:
                if isinstance(item, dict) and item.get("type") == "text":
                    content_parts.append(item.get("text", ""))

    # Shape 3: {"type": "summary", ...} or other system types — skip
    if role not in ("user", "assistant", "system"):
        return None

    content = "\n".join(p for p in content_parts if p).strip()
    if role == "user" and strip_harness:  # harness text arrives as user turns (#175)
        content = _meta_text(content) if obj.get("isMeta") else _strip_harness_text(content)
    # Bash-mode output pasted into a user turn is tool output too: keep a
    # marker, never the body (MS4CC#117).
    content = _BASH_OUTPUT.sub(r"<\1>[output omitted]</\1>", content).strip()
    if not content:
        return None

    return {"role": role, "content": scrub(content), "line_num": line_num}

# ---------------------------------------------------------------------------
# Indexer — ties it all together
# ---------------------------------------------------------------------------

class Indexer:
    def __init__(self, store: VectorStore, embedder: Embedder, verbose: bool = False):
        self.store = store
        self.embedder = embedder
        self.verbose = verbose

    def _log(self, msg: str):
        if self.verbose:
            print(msg)

    def _embed_and_store(self, chunks: list, label: str) -> int:
        """Embed and store chunks in batches of about SAVE_BATCH, saving each batch
        before the next is embedded (MS4CC#153). vectors.db moves forward while a long
        run works, and a run that is stopped keeps every saved batch: the next run
        starts from max_end_line_for_source, so it resumes after the last saved batch
        instead of starting over.

        Resume works in lines, not chunks, and a long turn is hard-split into chunks
        that share its line number. So a batch ends only where one chunk's last line
        is before the next chunk's first line (the test _storable uses): every line
        up to the highest saved end_line is saved whole. A batch runs forward past
        SAVE_BATCH to the next such boundary, so a single line with more chunks than
        SAVE_BATCH is one batch, never an empty one.

        If _storable holds a batch's failed tail back for retry, the run stops there.
        Saving a later batch would move the resume point past the held-back chunks,
        and the next run would never retry them.

        Prints progress with an ETA to stderr when there is more than one batch."""
        total = len(chunks)
        stored = 0
        started = time.monotonic()
        start = 0
        while start < total:
            end = min(total, start + SAVE_BATCH)
            while end < total and chunks[end - 1].end_line >= chunks[end].start_line:
                end += 1
            part = chunks[start:end]
            embedded = self.embedder.embed_batch([c.text for c in part])
            kept, vectors = self._storable(part, embedded)
            stored += self.store.upsert(kept, vectors)
            if is_failed_vector(embedded[-1]):  # _storable held this batch's tail back
                return stored
            if start > 0 or end < total:
                elapsed = time.monotonic() - started
                eta = elapsed / end * (total - end)
                print(f"[indexer] {label}: {end}/{total} chunks saved "
                      f"({elapsed:.0f} s, about {eta:.0f} s left)", file=sys.stderr, flush=True)
            start = end
        return stored

    def index_memory_file(self, path: Path) -> int:
        """Chunk + embed + store a single memory file. Returns number of new chunks."""
        if not path.exists():
            return 0
        # Scrub before chunking: a split can cut a secret across two chunks,
        # and a half-token matches no rule (upsert scrubs each chunk again).
        text = scrub(read_user_text(path))
        chunks = chunk_markdown(text, str(path))
        if not chunks:
            return 0
        # Embed BEFORE deleting: if any chunk failed, keep the previous chunks and
        # raise, so the caller doesn't record this file's hash and retries it.
        vectors = self.embedder.embed_batch([c.text for c in chunks])
        failed = sum(1 for v in vectors if is_failed_vector(v))
        if failed:
            raise RuntimeError(f"embedding failed for {failed}/{len(chunks)} chunk(s) of "
                               f"{path.name}; kept the previous chunks, will retry")
        # Delete any existing chunks for this path (handles file updates)
        self.store.delete_by_source_path(str(path))
        n = self.store.upsert(chunks, vectors)
        self._log(f"  indexed memory: {path.name} → {n} chunks")
        return n

    def index_transcript(self, path: Path) -> int:
        """Chunk + embed + store a transcript JSONL INCREMENTALLY. Returns new chunks.

        Session transcripts are append-only and a single resumed session can grow
        to hundreds of MB over many days. The old behaviour (delete all chunks for
        this path, then re-embed the whole file every checkpoint) was O(filesize)
        per checkpoint — it re-embedded the entire cumulative session each time and
        ran for many minutes once the file got large. Instead, we embed ONLY the
        turns added since the last index: look up the highest end_line already
        stored for this source_path, chunk just the tail beyond it (with absolute
        line numbers via start_line_offset), and append. No delete, no re-embed.

        Fallbacks: if nothing is stored yet, embed the whole file once (baseline).
        If the file is SHORTER than what we've stored (truncated/replaced — should
        never happen for an append-only transcript), rebuild from scratch.
        """
        if not path.exists():
            return 0
        text = path.read_text(encoding="utf-8")
        total_lines = text.count("\n") + 1
        last_embedded = self.store.max_end_line_for_source(str(path))

        # Incremental: embed only the tail past the last-embedded line.
        if last_embedded and last_embedded < total_lines:
            tail = "\n".join(text.split("\n")[last_embedded:])  # lines (last_embedded+1)..end
            chunks = chunk_transcript(tail, str(path), start_line_offset=last_embedded)
            if not chunks:
                return 0
            n = self._embed_and_store(chunks, f"{path.name} (incremental, from line {last_embedded + 1})")
            self._log(f"  indexed transcript (incremental): {path.name} +{n} chunks "
                      f"(from line {last_embedded + 1})")
            return n

        # Nothing new to add (already embedded up to the current end of file).
        if last_embedded and last_embedded == total_lines:
            return 0

        # Baseline (nothing stored yet) OR rebuild (last_embedded > total_lines,
        # i.e. the file shrank/was replaced → stale chunks must be cleared first).
        chunks = chunk_transcript(text, str(path))
        if not chunks:
            return 0
        self.store.delete_by_source_path(str(path))
        n = self._embed_and_store(chunks, f"{path.name} (full baseline)")
        self._log(f"  indexed transcript (full baseline): {path.name} → {n} chunks")
        return n

    def _storable(self, chunks: list, vectors: list) -> tuple[list, list]:
        """Drop failed embeds without moving the resume point past a retryable one.

        Transcript indexing resumes from the highest stored end_line. A failure
        that runs to the END of the pass looks like an outage: stop before it so
        the next checkpoint retries it. A failure with a success AFTER it means
        the embedder was up, so the chunk itself is the problem: drop just that
        one (counted in failed=N), or it would wedge the transcript and re-embed
        the whole growing tail every checkpoint.
        """
        n = len(vectors)
        tail = n
        while tail and is_failed_vector(vectors[tail - 1]):
            tail -= 1
        # A long turn is hard-split into chunks that share its line number. Back
        # off to a chunk that ENDS before the retried one starts, or resuming
        # from max(end_line) would skip the rest of that turn.
        if tail < n:
            while tail and chunks[tail - 1].end_line >= chunks[tail].start_line:
                tail -= 1
        keep = [i for i in range(tail) if not is_failed_vector(vectors[i])]
        if len(keep) < n:
            print(f"[indexer] {n - len(keep)}/{n} chunk(s) not stored "
                  f"({tail - len(keep)} failed mid-pass and dropped, "
                  f"{n - tail} retry next run)", file=sys.stderr)
        return [chunks[i] for i in keep], [vectors[i] for i in keep]

    def backfill(self, memory_dir: Path | None, transcripts_dir: Path | None) -> dict:
        """Re-index everything in the given directories. Returns counts."""
        counts = {"memory": 0, "transcript": 0}
        if memory_dir and memory_dir.exists():
            for p in sorted(memory_dir.glob("*.md")):
                try:
                    counts["memory"] += self.index_memory_file(p)
                except Exception as e:
                    print(f"  ERROR indexing {p.name}: {e}")
        if transcripts_dir and transcripts_dir.exists():
            for p in sorted(transcripts_dir.glob("*.jsonl")):
                try:
                    counts["transcript"] += self.index_transcript(p)
                except Exception as e:
                    print(f"  ERROR indexing {p.name}: {e}")
        return counts

# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import oscompat
    oscompat.utf8_stdio()
    import sys
    from pathlib import Path

    ORCHESTRATOR_DIR = Path(__file__).resolve().parent.parent
    memory_dir = ORCHESTRATOR_DIR / "memory"
    transcripts_dir = ORCHESTRATOR_DIR / "transcripts"
    db_path = ORCHESTRATOR_DIR / "vectors.db"

    store = VectorStore(db_path)
    store.init_schema()
    embedder = Embedder()
    idx = Indexer(store, embedder, verbose=True)

    if len(sys.argv) > 1 and sys.argv[1] == "backfill":
        print(f"Backfilling index from {memory_dir} and {transcripts_dir}...")
        counts = idx.backfill(memory_dir, transcripts_dir)
        print(f"New chunks: memory={counts['memory']}, transcript={counts['transcript']}")
        print(f"Total chunks in store: {store.count()}")
    else:
        print("Usage: python indexer.py backfill")
