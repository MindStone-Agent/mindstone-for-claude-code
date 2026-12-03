"""Tests for Indexer.index_transcript's batched save (MS4CC#153).

Each batch of chunks is saved before the next is embedded, so a run that is
stopped keeps what it saved and the next run resumes after it instead of
embedding the whole tail again.
"""

from __future__ import annotations

import importlib.util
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
    """One chunk per non-empty line, numbered from start_line_offset + 1."""
    out = []
    for i, line in enumerate(text.split("\n"), start=start_line_offset + 1):
        if line.strip():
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


class FakeEmbedder:
    """Embeds, counting every text; raises once it has embedded `stop_after` batches."""

    def __init__(self, stop_after: int | None = None):
        self.embedded: list[str] = []
        self.batches = 0
        self.stop_after = stop_after

    def embed_batch(self, texts):
        if self.stop_after is not None and self.batches >= self.stop_after:
            raise KeyboardInterrupt("stopped")
        self.batches += 1
        self.embedded.extend(texts)
        return [[0.0] for _ in texts]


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
