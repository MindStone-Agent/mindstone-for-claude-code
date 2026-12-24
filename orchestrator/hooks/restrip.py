"""Re-strip harness text from transcript chunks indexed before #176 (MS4CC #177).

#176 indexes a user turn's harness text (task notices, system reminders, command wrappers,
hook output, isMeta lines) as one marker line, but only in chunks indexed after it landed.
This re-chunks the older chunks that are mostly harness text, in place:

1. Select: a transcript chunk is notice-dominated when harness blocks are more than half of
   its characters (the pattern the #165 and #176 re-measures used). Chunks that share a line
   form one group (a long turn is split across chunks), and a group is re-chunked whole, so a
   turn is never indexed twice or cut.
2. Check each group, as the transcript streams (only one group's lines are held at a time):
   - chunking its lines the pre-#176 way must give back exactly the stored chunks. That proves
     the lines are the ones the chunks were made from, by this chunker; anything else (an older
     chunk format, a changed file) is reported and left alone;
   - no assistant turn may change, and every peer message (as the indexer's own
     `_peer_messages` finds it) must survive verbatim, turn by turn. By #176's own rule an
     unclosed peer tag, or a wrapper the indexer doesn't know, is not a peer message;
   - a group whose new chunks equal its stored ones has nothing to strip and is left alone.
3. The group that holds a source's last indexed line is left alone, so the incremental
   indexer's resume point (the highest stored end_line) can't move.
4. The new chunks are embedded into a staging file that keeps its progress, so an interrupted
   run resumes. A failed embed (the embedder's zero vector) stops the run before any swap.
   A stored vector is reused only for a chunk that is unchanged and not waiting on a re-scrub.
5. vectors.db is snapshotted with SQLite's backup API, to a new file that is kept. Then each
   source's groups are swapped in ONE transaction, each only if its stored rows are still
   the ones that were read and its staged chunks are still the planned ones.

The swap holds the store's write lock for seconds on a large source, and Claude Code's hooks
wait only 5 s for it, so recall and checkpoints fail meanwhile: run `--apply` with no Claude
Code session open.

The transcripts are never changed, and the old chunks stay in the snapshot: this corrects
what was indexed, it doesn't trim the store.

Usage (from the repo root):
    orchestrator/.venv/bin/python orchestrator/hooks/restrip.py --dry-run
    orchestrator/.venv/bin/python orchestrator/hooks/restrip.py --apply --snapshot <new file>
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

import indexer
from embedder import scrub
from vectorstore import Chunk, VectorStore, _blob_to_vec, _vec_to_blob, no_lone_surrogates

# The block pattern of the #165 and #176 re-measures: a harness tag with its content, or an
# unclosed one running to the end of the chunk.
NOTICE_BLOCK = re.compile(
    r"<(task-notification|system-reminder|command-name|command-message|command-args"
    r"|local-command-stdout|user-prompt-submit-hook)\b.*?(</\1>|\Z)",
    re.S,
)

SKIP_TAIL = "holds the last indexed line"
SKIP_NO_FILE = "transcript file not found"
SKIP_SHORT = "the transcript is shorter than the chunk"
SKIP_NOT_OURS = "the stored chunks aren't what this chunker made from these lines"
SKIP_ASSISTANT = "an assistant turn would change"
SKIP_PEER = "a peer message would not survive verbatim"
SKIP_UNCHANGED = "unchanged: nothing to strip"
SKIP_UNREAD = "lines not found in the transcript"
SKIP_EMPTY = "nothing left after stripping"


def notice_chars(text: str) -> int:
    return sum(len(m.group(0)) for m in NOTICE_BLOCK.finditer(text))


def notice_dominated(text: str) -> bool:
    return notice_chars(text) * 2 > len(text)


@dataclass
class Row:
    rowid: int
    chunk_id: str
    start: int
    end: int
    text: str


@dataclass
class Group:
    source: str
    rows: list[Row]
    skip: str = ""                        # why it is left alone; "" when it is replaced
    new: list[Chunk] = field(default_factory=list)
    reuse: dict[int, int] = field(default_factory=dict)  # new chunk index -> stored rowid with that exact chunk

    @property
    def start(self) -> int:
        return min(r.start for r in self.rows)

    @property
    def end(self) -> int:
        return max(r.end for r in self.rows)

    @property
    def old(self) -> dict[int, str]:
        return {r.rowid: r.chunk_id for r in self.rows}

    @property
    def key(self) -> str:
        h = hashlib.sha256(self.source.encode())
        h.update(json.dumps(sorted(self.old.items())).encode())
        return h.hexdigest()[:32]

    @property
    def plan_hash(self) -> str:
        """The planned new chunks, as the store will keep them."""
        return chunks_hash(_stored_form(c) for c in self.new)


def chunks_hash(forms) -> str:
    h = hashlib.sha256()
    for s, e, t in sorted(forms):
        h.update(f"{s}:{e}:{len(t)}:".encode())
        h.update(t.encode())
    return h.hexdigest()


def group_rows(rows: list[Row]) -> list[list[Row]]:
    """Rows linked by a shared line, in line order. Rows must be sorted by (start, end, rowid)."""
    groups: list[list[Row]] = []
    end = -1
    for r in rows:
        if groups and r.start <= end:
            groups[-1].append(r)
            end = max(end, r.end)
        else:
            groups.append([r])
            end = r.end
    return groups


def iter_line_ranges(path: Path, ranges: list[tuple[int, int]]):
    """Yield (range, lines) for each of the disjoint ranges, in order, as the file streams.
    Lines are numbered as index_transcript numbers them (Path.read_text().split("\\n"): text
    mode, universal newlines). A range the file ends inside is yielded with the lines it has."""
    want = sorted(ranges)
    if not want:
        return
    k = 0
    buf: list[str] = []
    with path.open(encoding="utf-8") as f:
        for n, line in enumerate(f, 1):
            if n < want[k][0]:
                continue
            buf.append(line[:-1] if line.endswith("\n") else line)
            if n == want[k][1]:
                yield want[k], buf
                buf = []
                k += 1
                if k == len(want):
                    return
    yield want[k], buf
    for r in want[k + 1:]:
        yield r, []


def read_line_ranges(path: Path, ranges: list[tuple[int, int]]) -> dict[tuple[int, int], list[str]]:
    """iter_line_ranges, collected: for tests and small reads."""
    return dict(iter_line_ranges(path, ranges))


def _stored_form(c: Chunk) -> tuple[int, int, str]:
    """A chunk as the store keeps it (upsert scrubs every chunk's text once more)."""
    return c.start_line, c.end_line, scrub(no_lone_surrogates(c.text))


def turn_guard(lines: list[str], first_line: int) -> str:
    """"" when stripping keeps every assistant turn and every peer message as they were, turn by
    turn; otherwise the reason to leave the group alone. Uses the indexer's own turn extraction
    and peer finder, so it can't drift from what #176 strips."""
    for i, raw in enumerate(lines):
        raw = raw.strip()
        if not raw:
            continue
        try:
            obj = json.loads(raw)
        except Exception:
            continue
        before = indexer._extract_turn(obj, first_line + i, strip_harness=False)
        after = indexer._extract_turn(obj, first_line + i, strip_harness=True)
        if not before:
            continue
        if before["role"] == "assistant":
            if not after or after["content"] != before["content"]:
                return SKIP_ASSISTANT
        elif before["role"] == "user":
            kept = after["content"] if after else ""
            spans = Counter(before["content"][a:b] for a, b in indexer._peer_messages(before["content"]))
            for span, n in spans.items():
                if kept.count(span) < n:
                    return SKIP_PEER
    return ""


def check_group(g: Group, lines: list[str], pending: set[int]) -> None:
    """Fill in g.new and g.reuse, or g.skip with the reason it is left alone."""
    if len(lines) != g.end - g.start + 1:
        g.skip = SKIP_SHORT
        return
    text = "\n".join(lines)
    stored = Counter((r.start, r.end, r.text) for r in g.rows)
    remade = Counter(_stored_form(c) for c in
                     indexer.chunk_transcript(text, g.source, start_line_offset=g.start - 1, strip_harness=False))
    if remade != stored:
        g.skip = SKIP_NOT_OURS
        return
    reason = turn_guard(lines, g.start)
    if reason:
        g.skip = reason
        return
    new = indexer.chunk_transcript(text, g.source, start_line_offset=g.start - 1)
    if not new:  # never delete a group's rows without new chunks for its lines
        g.skip = SKIP_EMPTY
        return
    if Counter(_stored_form(c) for c in new) == stored:
        g.skip = SKIP_UNCHANGED
        return
    g.new = new
    by_form = {(r.start, r.end, r.text): r.rowid for r in g.rows if r.rowid not in pending}
    for i, c in enumerate(new):
        rowid = by_form.get(_stored_form(c))
        if rowid is not None:
            g.reuse[i] = rowid


def _pending_rescrub(conn: sqlite3.Connection) -> set[int]:
    """Rows a re-scrub has rewritten but not re-embedded yet: their stored vector is stale."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name = '_rescrub_pending'").fetchone():
        return set()
    return {r for (r,) in conn.execute("SELECT rowid FROM _rescrub_pending")}


def plan(conn: sqlite3.Connection, only_source: str | None = None) -> list[Group]:
    """Every notice-dominated group, each with its new chunks or the reason it is left alone."""
    sources = [s for (s,) in conn.execute(
        "SELECT DISTINCT source_path FROM chunks WHERE source_type = 'transcript' ORDER BY source_path")]
    if only_source:
        sources = [s for s in sources if s == only_source]
    pending = _pending_rescrub(conn)
    picked: list[Group] = []
    for source in sources:
        rows = [Row(*r) for r in conn.execute(
            "SELECT rowid, chunk_id, start_line, end_line, text FROM chunks "
            "WHERE source_type = 'transcript' AND source_path = ? ORDER BY start_line, end_line, rowid",
            (source,))]
        if not rows:
            continue
        last = max(r.end for r in rows)
        groups = [Group(source, g) for g in group_rows(rows) if any(notice_dominated(r.text) for r in g)]
        path = Path(source)
        for g in groups:
            if g.end == last:
                g.skip = SKIP_TAIL
            elif not path.is_file():
                g.skip = SKIP_NO_FILE
        todo = {(g.start, g.end): g for g in groups if not g.skip}
        checked: set[tuple[int, int]] = set()
        if todo:
            for rng, lines in iter_line_ranges(path, list(todo)):
                check_group(todo[rng], lines, pending)  # only this group's lines are held
                checked.add(rng)
        for rng, g in todo.items():  # a group the stream never reached is never swapped
            if rng not in checked and not g.skip:
                g.skip = SKIP_UNREAD
                g.new, g.reuse = [], {}
        picked.extend(groups)
    return picked


def report(conn: sqlite3.Connection, groups: list[Group], out=None) -> dict:
    out = out or sys.stdout
    total = conn.execute("SELECT COUNT(*) FROM chunks WHERE source_type = 'transcript'").fetchone()[0]
    ok = [g for g in groups if not g.skip]
    old_rows = [r for g in ok for r in g.rows]
    new = [c for g in ok for c in g.new]
    stats = {
        "transcript_chunks": total,
        "groups": len(groups),
        "dominated_chunks": sum(notice_dominated(r.text) for g in groups for r in g.rows),
        "groups_replaced": len(ok),
        "chunks_replaced": len(old_rows),
        "new_chunks": len(new),
        "chars_before": sum(len(r.text) for r in old_rows),
        "chars_after": sum(len(_stored_form(c)[2]) for c in new),
        "dominated_after": sum(notice_dominated(_stored_form(c)[2]) for c in new),
        "vectors_reused": sum(len(g.reuse) for g in ok),
        "skipped": dict(Counter(g.skip for g in groups if g.skip)),
        "skipped_chunks": sum(len(g.rows) for g in groups if g.skip),
    }
    for k, v in stats.items():
        print(f"  {k}: {v}", file=out)
    for g in groups:
        if g.skip:
            print(f"  left alone: {g.source} lines {g.start}-{g.end} ({len(g.rows)} chunks): {g.skip}", file=out)
    return stats


class EmbedFailed(RuntimeError):
    pass


def _staging(path: Path) -> sqlite3.Connection:
    st = sqlite3.connect(path)
    st.executescript("""
        CREATE TABLE IF NOT EXISTS staged_group (key TEXT PRIMARY KEY, source TEXT NOT NULL, chunks INTEGER NOT NULL,
            plan_hash TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS staged_chunk (key TEXT NOT NULL, idx INTEGER NOT NULL, start_line INTEGER NOT NULL,
            end_line INTEGER NOT NULL, text TEXT NOT NULL, metadata_json TEXT NOT NULL, vec BLOB NOT NULL,
            PRIMARY KEY (key, idx));
    """)
    st.commit()
    return st


def embed_into_staging(store: VectorStore, embedder, groups: list[Group], staging: Path,
                       batch: int = 256, out=None) -> int:
    """Embed every replaced group's new chunks into the staging file; a group is recorded only
    when all of its chunks are. Groups staged by an earlier run are kept. Returns chunks embedded."""
    out = out or sys.stdout
    st = _staging(staging)
    conn = store._conn_or_init()
    staged = dict(st.execute("SELECT key, plan_hash FROM staged_group"))
    done = set()
    for g in groups:
        if g.skip or staged.get(g.key) != g.plan_hash:
            continue
        rows = st.execute("SELECT start_line, end_line, text FROM staged_chunk WHERE key = ?", (g.key,)).fetchall()
        if chunks_hash(rows) == g.plan_hash:
            done.add(g.key)
    todo = [g for g in groups if not g.skip and g.key not in done]
    for g in todo:  # staged under another plan, or altered since: stage it again from scratch
        st.execute("DELETE FROM staged_chunk WHERE key = ?", (g.key,))
        st.execute("DELETE FROM staged_group WHERE key = ?", (g.key,))
    st.commit()
    embedded = 0
    pos = 0
    while pos < len(todo):
        part: list[Group] = []
        need = 0
        while pos < len(todo):
            more = len(todo[pos].new) - len(todo[pos].reuse)
            if part and need + more > batch:
                break
            part.append(todo[pos])
            need += more
            pos += 1
        texts = [_stored_form(c)[2] for g in part for i, c in enumerate(g.new) if i not in g.reuse]
        failed = embedder.stats.get("failed", 0) if hasattr(embedder, "stats") else 0
        vecs = embedder.embed_batch(texts) if texts else []
        if len(vecs) != len(texts) or any(not any(v) for v in vecs) or (
                hasattr(embedder, "stats") and embedder.stats.get("failed", 0) > failed):
            st.close()
            raise EmbedFailed("an embed failed (zero vector); nothing was swapped, and a rerun resumes "
                              f"after the {len(done)} groups staged so far")
        it = iter(vecs)
        for g in part:
            for i, c in enumerate(g.new):
                if i in g.reuse:
                    blob = conn.execute("SELECT embedding FROM vec_chunks WHERE rowid = ?",
                                        (g.reuse[i],)).fetchone()[0]
                else:
                    blob = _vec_to_blob(next(it))
                s, e, text = _stored_form(c)
                st.execute("INSERT OR REPLACE INTO staged_chunk VALUES (?, ?, ?, ?, ?, ?, ?)",
                           (g.key, i, s, e, text, json.dumps(c.metadata), blob))
            st.execute("INSERT OR REPLACE INTO staged_group VALUES (?, ?, ?, ?)",
                       (g.key, g.source, len(g.new), g.plan_hash))
            done.add(g.key)
        st.commit()
        embedded += len(texts)
        print(f"  staged {len(done)} groups ({embedded} chunks embedded this run)", file=out)
    st.close()
    return embedded


def snapshot(store: VectorStore, dest: Path) -> None:
    """A consistent copy of the store, to a file that must not exist yet."""
    if dest.exists():
        raise FileExistsError(f"{dest} exists; the snapshot is never overwritten, so name a new file")
    dest.parent.mkdir(parents=True, exist_ok=True)
    target = sqlite3.connect(dest)
    try:
        store._conn_or_init().backup(target)
    finally:
        target.close()


def swap(store: VectorStore, groups: list[Group], staging: Path) -> dict:
    """Each source's staged groups in one transaction. Returns swapped, stale and mismatched counts.
    A group whose staged chunks aren't the planned ones (`staged_mismatch`) is left alone."""
    st = _staging(staging)
    counts = {"swapped": 0, "stale": 0, "staged_mismatch": 0}
    by_source: dict[str, list[Group]] = {}
    for g in groups:
        if not g.skip:
            by_source.setdefault(g.source, []).append(g)
    for source, gs in by_source.items():
        batch = []
        for g in gs:
            meta = st.execute("SELECT chunks, plan_hash FROM staged_group WHERE key = ?", (g.key,)).fetchone()
            if meta is None:
                raise RuntimeError(f"group {g.key} isn't staged; run the embed step first")
            rows = st.execute("SELECT start_line, end_line, text, metadata_json, vec FROM staged_chunk "
                              "WHERE key = ? ORDER BY idx", (g.key,)).fetchall()
            if len(rows) != meta[0]:
                raise RuntimeError(f"group {g.key} is staged with {len(rows)} of {meta[0]} chunks")
            if meta[1] != g.plan_hash or chunks_hash((s, e, t) for s, e, t, _, _ in rows) != g.plan_hash:
                counts["staged_mismatch"] += 1
                continue
            chunks = [Chunk(source_type="transcript", source_path=source, start_line=s, end_line=e,
                            text=t, metadata=json.loads(m)) for s, e, t, m, _ in rows]
            batch.append((g.old, chunks, [_blob_to_vec(v) for *_, v in rows]))
        for ok in store.replace_groups(batch):
            counts["swapped" if ok else "stale"] += 1
    st.close()
    return counts


def open_read_only(db: Path) -> sqlite3.Connection:
    """The store, read-only. The path goes through a file URI (as_uri percent-encodes #, ? and %),
    so no path can drop mode=ro or name another file."""
    return sqlite3.connect(Path(db).resolve().as_uri() + "?mode=ro", uri=True)


def main(argv: list[str] | None = None) -> int:
    root = Path(__file__).resolve().parent.parent
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--db", type=Path, default=root / "vectors.db")
    ap.add_argument("--staging", type=Path, default=None, help="default: <db>.restrip-177")
    ap.add_argument("--source", default=None, help="only this transcript path")
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--apply", action="store_true")
    ap.add_argument("--snapshot", type=Path, help="with --apply: a new file for the store's copy")
    ap.add_argument("--batch", type=int, default=256)
    a = ap.parse_args(argv)
    if not a.db.is_file():
        ap.error(f"{a.db} is not a file")
    if a.apply and not a.snapshot:
        ap.error("--apply needs --snapshot <new file>: the store is copied before anything changes")
    if a.apply and a.snapshot.exists():
        ap.error(f"{a.snapshot} exists; name a new file")
    staging = a.staging or a.db.with_name(a.db.name + ".restrip-177")

    if a.dry_run:  # read-only: a dry run never writes, or creates, a database
        conn = open_read_only(a.db)
        print(f"planning ({a.db}, read-only)")
        report(conn, plan(conn, a.source))
        conn.close()
        return 0

    store = VectorStore(a.db)
    conn = store._conn_or_init()
    conn.execute("PRAGMA busy_timeout = 60000")  # a checkpoint may hold the write lock briefly
    print(f"planning ({a.db})")
    groups = plan(conn, a.source)
    report(conn, groups)

    from embedder import Embedder
    print(f"embedding into {staging}")
    embed_into_staging(store, Embedder(), groups, staging, batch=a.batch)
    print(f"snapshot to {a.snapshot}")
    snapshot(store, a.snapshot)
    counts = swap(store, groups, staging)
    print(f"  swapped groups: {counts['swapped']}; left alone (changed since read): {counts['stale']}; "
          f"left alone (staged chunks not the planned ones): {counts['staged_mismatch']}")
    print(f"  transcript chunks now: {store.count('transcript')}")
    return 0


if __name__ == "__main__":
    import oscompat
    oscompat.utf8_stdio()
    sys.exit(main())
