"""Edge cases of the batched transcript save (MS4CC#153, reported on #157).

Saving a transcript in batches must keep every rule the single save had. The rule that
matters most: within one pass, a chunk that failed to embed and is followed by a later
success is dropped (the embedder was up, so the chunk itself is the problem), and only a
failure at the END of the pass is held back for the next run. Held-back chunks carry into
the next batch, so one decision covers everything embedded so far, as it did over a whole
pass. These tests build real transcripts, chunk them with the real chunker and save them
into a scratch vectors.db with a fake embedder; a smaller SAVE_BATCH stands in for 500.

Rows:
  1. two overlapping first runs lose no chunk
  2. a long turn whose last chunk always fails, followed by more lines
  3. a block of failing chunks as long as a batch (first batch, and a middle batch)
  4. an HTTP 200 answer carrying a zero vector at the end of a batch
  5. a closed stderr does not abort a clean run
  6. an error in a later batch: the reported count is what the store holds
  7. a failure held back at the end of the transcript is named in the verdict
"""

from __future__ import annotations

import json
import re
import sys
import threading
from pathlib import Path

import pytest

pytest.importorskip("sqlite_vec")

HOOKS = str(Path(__file__).resolve().parents[1] / "hooks")
_MODULES = ("indexer", "vectorstore", "embedder", "scrubber", "session_end")

BATCH = 5  # stands in for SAVE_BATCH = 500
FAIL = "QQALWAYSFAILQQ"  # an embed of a text holding this fails (the embedder gives back a zero vector, counts it)
ZERO = "QQZEROVECQQ"  # the server answers 200 with a zero vector for a text holding this (not counted)
BOOM = "QQBOOMQQ"  # saving a batch that holds this raises
VECTOR = [1.0] + [0.0] * 767


@pytest.fixture
def hooks(monkeypatch, tmp_path):
    """The hook modules, imported fresh, with HOME and the config folder under tmp_path and the
    save batch set small. Dropped again afterwards so no other test file sees them."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / "cc"))
    monkeypatch.syspath_prepend(HOOKS)
    saved = {m: sys.modules.pop(m) for m in _MODULES if m in sys.modules}
    try:
        import embedder
        import indexer
        import session_end
        import vectorstore
        monkeypatch.setattr(indexer, "SAVE_BATCH", BATCH, raising=False)
        monkeypatch.setattr(session_end, "DB_PATH", tmp_path / "vectors.db")
        yield SimpleHooks(indexer, vectorstore, embedder, session_end)
    finally:
        for m in _MODULES:
            sys.modules.pop(m, None)
        sys.modules.update(saved)


class SimpleHooks:
    def __init__(self, indexer, vectorstore, embedder, session_end):
        self.I, self.V, self.E, self.S = indexer, vectorstore, embedder, session_end


class FakeEmbedder:
    """Zero vector for a text holding FAIL (counted in stats, as the real embedder counts it) or ZERO (a
    200 answer: not counted); a stand-in for the real Embedder."""

    def __init__(self, on_call=None):
        self.stats = {"truncated": 0, "failed": 0}
        self.calls = 0
        self.on_call = on_call

    def embed_batch(self, texts):
        self.calls += 1
        if self.on_call:
            self.on_call(self.calls)
        out = []
        for t in texts:
            if FAIL in t:
                self.stats["failed"] += 1
                out.append([0.0] * 768)
            elif ZERO in t:
                out.append([0.0] * 768)
            else:
                out.append(list(VECTOR))
        return out


def _prose(tag: str, n: int, mark: str = "") -> str:
    words = "alpha bravo charlie delta echo foxtrot golf hotel india juliet kilo lima mike november".split()
    parts, i, total = [], 0, 0
    while total < n:
        w = f"{words[i % len(words)]}{tag}x{i}"
        parts.append(w)
        total += len(w) + 1
        i += 1
    text = " ".join(parts)[:n]
    return text[: n - len(mark) - 1] + " " + mark if mark else text


def _line(role: str, text: str) -> str:
    return json.dumps({"type": role, "message": {"role": role, "content": [{"type": "text", "text": text}]}})


def build(h, path: Path, spec: list) -> list:
    """Write a transcript from spec and return its chunks (from the real chunker). spec items:
    ("short", n) or ("short", n, {index_within_group: marker}) are n one-chunk lines;
    ("long", k) or ("long", k, marker) is one turn of about k chunks, the marker in its last one."""
    I = h.I
    rows, k = [], 0
    short = I.TARGET_CHUNK_CHARS * 2 // 3  # over half the packing target: one chunk per turn
    for item in spec:
        if item[0] == "short":
            marks = item[2] if len(item) > 2 else {}
            for j in range(item[1]):
                role = "user" if k % 2 == 0 else "assistant"
                rows.append(_line(role, _prose(f"s{k}", short, marks.get(j, ""))))
                k += 1
        else:
            avail = max(128, max(256, I.MAX_CHUNK_CHARS - (len(str(path)) + 80)) - len("[assistant]: "))
            text = _prose(f"L{k}", avail * item[1], item[2] if len(item) > 2 else "")
            rows.append(_line("assistant", text))
            k += 1
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")
    chunks = I.chunk_transcript(path.read_text(encoding="utf-8"), str(path))
    return chunks


def stored_ids(h, db: Path, path: Path) -> set:
    store = h.V.VectorStore(db)
    try:
        rows = store._conn_or_init().execute(
            "SELECT chunk_id FROM chunks WHERE source_path = ?", (str(path),)).fetchall()
    finally:
        store.close()
    return {r[0] for r in rows}


def good_ids(chunks, bad=(FAIL, ZERO)) -> set:
    return {c.compute_id() for c in chunks if not any(b in c.text for b in bad)}


def new_store(h, db: Path):
    store = h.V.VectorStore(db)
    store.init_schema()
    return store


# ---------------------------------------------------------------------------
# Row 1
# ---------------------------------------------------------------------------

def test_two_overlapping_first_runs_lose_no_chunk(hooks, tmp_path):
    """Two runs find nothing stored. Run A clears the transcript's rows while run B has saved its first batch
    and goes on to save the rest; A is then stopped before it saves. After that, one more normal run stores
    every chunk: no chunk is lost for good, and the next run does not skip a prefix."""
    h = hooks
    p, db = tmp_path / "session.jsonl", tmp_path / "vectors.db"
    chunks = build(h, p, [("short", 3 * BATCH)])
    assert len(chunks) == 3 * BATCH
    new_store(h, db).close()

    a_read, a_may_delete, a_deleted = threading.Event(), threading.Event(), threading.Event()
    res = {}

    class AStore(h.V.VectorStore):
        def max_end_line_for_source(self, source_path):
            n = super().max_end_line_for_source(source_path)
            a_read.set()  # A has found nothing stored
            return n

        def delete_by_source_path(self, source_path):
            a_may_delete.wait(10)
            n = super().delete_by_source_path(source_path)
            a_deleted.set()
            return n

    class BStore(h.V.VectorStore):
        saves = 0

        def upsert(self, chunks, vectors):
            n = super().upsert(chunks, vectors)
            BStore.saves += 1
            if BStore.saves == 1:  # B's first save is done: let A's delete land now
                a_may_delete.set()
                a_deleted.wait(3)
            return n

    class StoppedBeforeItSaves:
        stats = {"truncated": 0, "failed": 0}

        def embed_batch(self, texts):
            raise KeyboardInterrupt("run A stopped before its first save")

    def run(name, store_cls, emb):
        store = store_cls(db)
        store.init_schema()
        try:
            res[name] = h.I.Indexer(store, emb).index_transcript(p)
        except BaseException as e:  # noqa: BLE001
            res[name] = e
        finally:
            store.close()

    b_emb = FakeEmbedder(on_call=lambda n: a_read.wait(10) if n == 1 else None)
    ta = threading.Thread(target=run, args=("A", AStore, StoppedBeforeItSaves()))
    tb = threading.Thread(target=run, args=("B", BStore, b_emb))
    ta.start(); tb.start(); ta.join(); tb.join()
    assert not isinstance(res["B"], BaseException), res["B"]

    store = h.V.VectorStore(db)
    try:
        h.I.Indexer(store, FakeEmbedder()).index_transcript(p)  # one more normal run
    finally:
        store.close()
    have, want = stored_ids(h, db, p), good_ids(chunks)
    assert have == want, f"{len(want - have)} of {len(want)} chunks are missing after the next run"


# ---------------------------------------------------------------------------
# Row 2
# ---------------------------------------------------------------------------

def test_a_long_turns_failing_last_chunk_followed_by_lines_stores_every_good_chunk(hooks, tmp_path):
    """Short lines, a turn of more chunks than a batch whose last chunk always fails, then more lines. The
    later lines prove the embedder was up, so only the failed chunk is dropped: run 1 stores all the rest."""
    h = hooks
    p, db = tmp_path / "session.jsonl", tmp_path / "vectors.db"
    chunks = build(h, p, [("short", BATCH), ("long", BATCH + 7, FAIL), ("short", 2 * BATCH)])
    bad = [i for i, c in enumerate(chunks) if FAIL in c.text]
    turn = [i for i, c in enumerate(chunks) if c.start_line == BATCH + 1]
    assert len(turn) > BATCH and bad == [turn[-1]] and turn[-1] < len(chunks) - 1  # the shape above

    store = new_store(h, db)
    try:
        h.I.Indexer(store, FakeEmbedder()).index_transcript(p)
    finally:
        store.close()
    have, want = stored_ids(h, db, p), good_ids(chunks)
    assert have == want, f"run 1 stored {len(have & want)} of {len(want)} good chunks"


# ---------------------------------------------------------------------------
# Row 3
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("first", [0, BATCH], ids=["block-in-batch-1", "block-in-a-middle-batch"])
def test_a_block_of_failing_chunks_as_long_as_a_batch_does_not_stop_the_good_ones(hooks, tmp_path, first):
    """BATCH failing chunks in a row, then good ones after them. The block is the whole of batch 1, or the whole
    of a middle batch. Good chunks follow it, so the embedder was up: run 1 drops the block and stores the rest."""
    h = hooks
    p, db = tmp_path / "session.jsonl", tmp_path / "vectors.db"
    marks = {j: FAIL for j in range(first, first + BATCH)}
    chunks = build(h, p, [("short", 3 * BATCH, marks)])
    assert len(chunks) == 3 * BATCH and sum(FAIL in c.text for c in chunks) == BATCH

    store = new_store(h, db)
    try:
        h.I.Indexer(store, FakeEmbedder()).index_transcript(p)
    finally:
        store.close()
    have, want = stored_ids(h, db, p), good_ids(chunks)
    assert have == want, f"run 1 stored {len(have & want)} of {len(want)} good chunks"


# ---------------------------------------------------------------------------
# Row 4
# ---------------------------------------------------------------------------

def test_a_zero_vector_answered_with_200_at_the_end_of_a_batch_stores_the_other_chunks(hooks, tmp_path):
    """The server answers 200 and a zero vector for the last chunk of batch 1 (the embedder does not count it as
    failed). Run 1 stores every other chunk, as one pass over the whole transcript does. The checkpoint
    verdict for this case is a separate matter and is not checked here."""
    h = hooks
    p, db = tmp_path / "session.jsonl", tmp_path / "vectors.db"
    chunks = build(h, p, [("short", 3 * BATCH, {BATCH - 1: ZERO})])
    assert len(chunks) == 3 * BATCH and [i for i, c in enumerate(chunks) if ZERO in c.text] == [BATCH - 1]

    store = new_store(h, db)
    try:
        h.I.Indexer(store, FakeEmbedder()).index_transcript(p)
    finally:
        store.close()
    have, want = stored_ids(h, db, p), good_ids(chunks)
    assert have == want, f"run 1 stored {len(have & want)} of {len(want)} good chunks"


# ---------------------------------------------------------------------------
# Row 5
# ---------------------------------------------------------------------------

class _ClosedPipe:
    """A stderr whose reader has gone away."""

    def write(self, s):
        raise BrokenPipeError(32, "Broken pipe")

    def flush(self):
        raise BrokenPipeError(32, "Broken pipe")


def test_a_closed_stderr_does_not_abort_a_run_with_clean_data(hooks, tmp_path, monkeypatch):
    """Every chunk embeds. With stderr closed, the run still stores every chunk and raises nothing."""
    h = hooks
    p, db = tmp_path / "session.jsonl", tmp_path / "vectors.db"
    chunks = build(h, p, [("short", 3 * BATCH)])
    store = new_store(h, db)
    real_stderr, raised = sys.stderr, None
    monkeypatch.setattr(sys, "stderr", _ClosedPipe())
    try:
        h.I.Indexer(store, FakeEmbedder()).index_transcript(p)
    except OSError as e:
        raised = e
    finally:
        monkeypatch.setattr(sys, "stderr", real_stderr)
        store.close()
    assert raised is None, f"the run raised {type(raised).__name__} on a closed stderr"
    have, want = stored_ids(h, db, p), good_ids(chunks)
    assert have == want, f"stored {len(have)} of {len(want)} chunks"


# ---------------------------------------------------------------------------
# Row 6
# ---------------------------------------------------------------------------

def test_an_error_in_a_later_batch_reports_the_count_the_store_holds(hooks, tmp_path, monkeypatch):
    """A save raises in batch 3. Whatever was saved before it is in the store, and the checkpoint's count for
    the transcript is the number of chunks actually there."""
    h = hooks
    p = tmp_path / "session.jsonl"
    chunks = build(h, p, [("short", 3 * BATCH - 1), ("short", 1, {0: BOOM})])  # the last chunk is in batch 3
    assert len(chunks) == 3 * BATCH and BOOM in chunks[-1].text

    real = h.V.VectorStore.upsert

    def upsert(self, cs, vectors):
        if any(BOOM in c.text for c in cs):
            import sqlite3
            raise sqlite3.OperationalError("database or disk is full (simulated)")
        return real(self, cs, vectors)

    monkeypatch.setattr(h.V.VectorStore, "upsert", upsert)
    monkeypatch.setattr(h.E, "Embedder", FakeEmbedder)  # vectorize_transcript builds its embedder from this

    result = h.S.vectorize_transcript(p)
    assert result["error"], "the save was meant to fail"
    in_store = len(stored_ids(h, tmp_path / "vectors.db", p))
    assert result["chunks"] == in_store, f"reported {result['chunks']} chunks, the store holds {in_store}"


# ---------------------------------------------------------------------------
# Row 7
# ---------------------------------------------------------------------------

def test_a_failure_held_back_at_the_end_of_the_transcript_is_named_in_the_verdict(hooks, tmp_path, monkeypatch):
    """The last chunk fails to embed and nothing follows it, so it is held back for the next run. The checkpoint
    verdict (not_indexed) then has a line that names where it is held: the transcript line it starts at."""
    h = hooks
    p = tmp_path / "session.jsonl"
    n = 2 * BATCH + 2
    chunks = build(h, p, [("short", n - 1), ("short", 1, {0: FAIL})])
    assert len(chunks) == n and FAIL in chunks[-1].text
    monkeypatch.setattr(h.E, "Embedder", FakeEmbedder)

    result = h.S.vectorize_transcript(p)
    assert len(stored_ids(h, tmp_path / "vectors.db", p)) == n - 1  # held back, so not stored
    problems = h.S.not_indexed(result, 0, [])
    held_line = chunks[-1].start_line
    assert any(re.search(rf"\b{held_line}\b", line) for line in problems), \
        f"no verdict line names line {held_line}: {problems}"
