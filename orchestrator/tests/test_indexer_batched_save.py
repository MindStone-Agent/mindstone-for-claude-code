"""Tests for Indexer.index_transcript's batched save (MS4CC#153).

Each batch of chunks is saved before the next is embedded, so a run that is
stopped keeps what it saved and the next run resumes after it instead of
embedding the whole tail again. A batch ends only between lines, so a long turn
split into several chunks is saved whole or not at all.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

HOOKS = str(Path(__file__).resolve().parents[1] / "hooks")
_HOOK_MODULES = ("indexer", "vectorstore", "embedder", "scrubber")


@pytest.fixture
def I(monkeypatch):
    """The indexer module. The store here is a fake, but vectorstore imports sqlite_vec at import time: where that is
    missing it is stubbed for this test only, and every module imported under the stub is dropped afterwards, so no
    other test file sees the stub (their own sqlite_vec skips still apply)."""
    monkeypatch.syspath_prepend(HOOKS)
    stubbed = importlib.util.find_spec("sqlite_vec") is None
    saved = {m: sys.modules.pop(m) for m in _HOOK_MODULES if m in sys.modules}
    if stubbed:
        sys.modules["sqlite_vec"] = SimpleNamespace(load=lambda conn: None)
    try:
        import indexer
        yield indexer
    finally:
        for m in _HOOK_MODULES:
            sys.modules.pop(m, None)
        if stubbed:
            sys.modules.pop("sqlite_vec", None)
        sys.modules.update(saved)


def fake_chunks(text: str, source_path: str, start_line_offset: int = 0):
    """One chunk per non-empty line, numbered from start_line_offset + 1. A line "long N" is a long
    turn: N chunks that all carry its line number, as chunk_transcript makes of a hard-split turn."""
    out = []
    for i, line in enumerate(text.split("\n"), start=start_line_offset + 1):
        if line.startswith("long "):
            for k in range(int(line.split()[1])):
                out.append(SimpleNamespace(text=f"line {i} part {k}", source_path=source_path,
                                           start_line=i, end_line=i))
        elif line.strip():
            out.append(SimpleNamespace(text=line, source_path=source_path, start_line=i, end_line=i))
    return out


class FakeStore:
    def __init__(self):
        self.rows: list = []

    def max_end_line_for_source(self, source_path: str) -> int:
        ends = [c.end_line for c in self.rows if c.source_path == source_path]
        return max(ends) if ends else 0

    def upsert(self, chunks, vectors):
        assert len(chunks) == len(vectors)
        self.rows.extend(chunks)
        return len(chunks)

    def delete_by_source_path(self, source_path: str) -> int:
        before = len(self.rows)
        self.rows = [c for c in self.rows if c.source_path != source_path]
        return before - len(self.rows)


VECTOR = [1.0] + [0.0] * 767  # non-zero: the indexer treats an all-zero vector as a failed embed
FAILED = [0.0] * 768


class FakeEmbedder:
    """Embeds, counting every text; raises once it has embedded `stop_after` batches. A text in
    `fail` gets the zero vector, which is how the real embedder reports a text it could not embed."""

    def __init__(self, stop_after: int | None = None, fail: set[str] = frozenset()):
        self.embedded: list[str] = []
        self.batches = 0
        self.sizes: list[int] = []
        self.stop_after = stop_after
        self.fail = fail

    def embed_batch(self, texts):
        if self.stop_after is not None and self.batches >= self.stop_after:
            raise KeyboardInterrupt("stopped")
        self.batches += 1
        self.sizes.append(len(texts))
        self.embedded.extend(texts)
        return [list(FAILED if t in self.fail else VECTOR) for t in texts]


@pytest.fixture
def transcript(I, tmp_path, monkeypatch):
    monkeypatch.setattr(I, "chunk_transcript", fake_chunks)
    monkeypatch.setattr(I, "SAVE_BATCH", 10)
    p = tmp_path / "session.jsonl"
    p.write_text("\n".join(f"line {i}" for i in range(1, 46)) + "\n")  # 45 lines -> 45 chunks, 5 batches
    return p


def test_a_stopped_baseline_keeps_its_saved_batches_and_the_next_run_resumes(I, transcript):
    store = FakeStore()
    first = FakeEmbedder(stop_after=2)
    with pytest.raises(KeyboardInterrupt):
        I.Indexer(store, first).index_transcript(transcript)
    assert [c.end_line for c in store.rows] == list(range(1, 21))  # two batches saved before the stop

    second = FakeEmbedder()
    n = I.Indexer(store, second).index_transcript(transcript)
    assert n == 25
    assert second.embedded == [f"line {i}" for i in range(21, 46)]  # nothing saved is embedded again
    assert [c.end_line for c in store.rows] == list(range(1, 46))


def test_a_stopped_incremental_run_resumes_after_its_last_saved_batch(I, transcript):
    store = FakeStore()
    store.rows = fake_chunks("\n".join(f"line {i}" for i in range(1, 6)), str(transcript))  # 5 lines already indexed
    with pytest.raises(KeyboardInterrupt):
        I.Indexer(store, FakeEmbedder(stop_after=1)).index_transcript(transcript)
    assert max(c.end_line for c in store.rows) == 15
    second = FakeEmbedder()
    I.Indexer(store, second).index_transcript(transcript)
    assert second.embedded == [f"line {i}" for i in range(16, 46)]


def test_progress_with_an_eta_is_printed_per_batch(I, transcript, capsys):
    I.Indexer(FakeStore(), FakeEmbedder()).index_transcript(transcript)
    err = capsys.readouterr().err
    assert "10/45 chunks saved" in err
    assert "45/45 chunks saved" in err
    assert "left)" in err


def test_one_batch_prints_no_progress(I, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(I, "chunk_transcript", fake_chunks)
    p = tmp_path / "small.jsonl"
    p.write_text("a\nb\nc\n")
    assert I.Indexer(FakeStore(), FakeEmbedder()).index_transcript(p) == 3
    assert "chunks saved" not in capsys.readouterr().err


def test_a_long_turn_cut_by_a_stop_in_batch_2_is_stored_whole(I, tmp_path, monkeypatch):
    """The real chunker and a scratch vectors.db: 9 short turns, one long turn that makes several
    chunks, 4 short turns. The 10th chunk is the long turn's first piece, so a cut after SAVE_BATCH
    chunks lands inside that turn. Stop in batch 2, run again: every chunk is stored."""
    if isinstance(sys.modules.get("sqlite_vec"), SimpleNamespace):  # the fixture's stub: no real store here
        pytest.skip("needs sqlite_vec (the store's extension)")
    monkeypatch.setattr(I, "SAVE_BATCH", 10)

    def turn(role: str, chars: int, tag: str) -> str:
        words, n = [], 0
        while sum(len(w) + 1 for w in words) < chars:
            words.append(f"{tag}w{n}")
            n += 1
        text = " ".join(words)[:chars]
        return json.dumps({"type": role, "message": {"role": role, "content": [{"type": "text", "text": text}]}})

    short = I.TARGET_CHUNK_CHARS * 2 // 3  # over half the packing target: one chunk per turn
    rows = [turn("user" if k % 2 == 0 else "assistant", short, f"s{k}") for k in range(9)]
    rows.append(turn("assistant", I.MAX_CHUNK_CHARS * 5, "long"))
    rows += [turn("user" if k % 2 == 0 else "assistant", short, f"t{k}") for k in range(4)]
    p = tmp_path / "session.jsonl"
    p.write_text("\n".join(rows) + "\n", encoding="utf-8")

    want = I.chunk_transcript(p.read_text(encoding="utf-8"), str(p))
    per_line = [sum(1 for c in want if c.start_line == ln == c.end_line) for ln in range(1, 15)]
    assert per_line[:9] == [1] * 9 and per_line[10:] == [1] * 4 and per_line[9] > 1  # the shape above
    assert len(want) == 13 + per_line[9]

    store = I.VectorStore(tmp_path / "vectors.db")
    store.init_schema()
    with pytest.raises(KeyboardInterrupt):
        I.Indexer(store, FakeEmbedder(stop_after=1)).index_transcript(p)
    I.Indexer(store, FakeEmbedder()).index_transcript(p)

    rows = store._conn_or_init().execute(
        "SELECT chunk_id FROM chunks WHERE source_path = ?", (str(p),)).fetchall()
    assert len(rows) == len(want)
    assert sorted(r[0] for r in rows) == sorted(c.compute_id() for c in want)


def test_a_line_with_more_chunks_than_a_batch_is_one_batch(I, tmp_path, monkeypatch):
    """A single turn with more chunks than SAVE_BATCH: the batch runs forward to the end of that
    turn instead of backing off to nothing, and a stop after it loses none of the turn."""
    monkeypatch.setattr(I, "chunk_transcript", fake_chunks)
    monkeypatch.setattr(I, "SAVE_BATCH", 10)
    p = tmp_path / "session.jsonl"
    p.write_text("line 1\nline 2\nlong 25\nline 4\nline 5\nline 6\n")  # 30 chunks, 25 of them on line 3

    store = FakeStore()
    first = FakeEmbedder(stop_after=1)
    with pytest.raises(KeyboardInterrupt):
        I.Indexer(store, first).index_transcript(p)
    assert first.sizes == [27]  # lines 1 and 2, and all 25 chunks of line 3
    assert len(store.rows) == 27

    second = FakeEmbedder()
    assert I.Indexer(store, second).index_transcript(p) == 3
    assert second.embedded == ["line 4", "line 5", "line 6"]
    assert sorted((c.start_line, c.text) for c in store.rows) == \
        sorted((c.start_line, c.text) for c in fake_chunks(p.read_text(), str(p)))


def test_a_held_back_failed_tail_stops_the_run(I, transcript):
    """Batch 1's last two chunks fail to embed, so they are held back for retry, and batch 2 would
    embed fine. Saving batch 2 would move the resume point past the held-back chunks, so the run
    stops at them; the next run retries them."""
    store = FakeStore()
    first = FakeEmbedder(fail={"line 9", "line 10"})
    assert I.Indexer(store, first).index_transcript(transcript) == 8
    assert first.batches == 1  # batch 2 was never embedded
    assert store.max_end_line_for_source(str(transcript)) == 8  # nothing past the held-back tail

    second = FakeEmbedder()
    assert I.Indexer(store, second).index_transcript(transcript) == 37
    assert second.embedded[:2] == ["line 9", "line 10"]
    assert [c.end_line for c in store.rows] == list(range(1, 46))
