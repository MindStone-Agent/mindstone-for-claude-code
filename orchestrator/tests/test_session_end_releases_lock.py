"""session_end's transcript pass must release the store's write lock even when an
upsert fails, so the memory reindex that follows in the same process can write.

The failure is forced with an embedder that returns vectors of the wrong size.
The store object is kept alive on purpose: without the explicit close, its
connection (and the transaction the failed write opened) would outlive the call.

Needs sqlite_vec (the store's extension); skipped where it isn't installed.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pytest

HOOKS = Path(__file__).resolve().parents[1] / "hooks"
sys.path.insert(0, str(HOOKS))
pytest.importorskip("sqlite_vec")

import embedder  # noqa: E402
import session_end  # noqa: E402
import vectorstore  # noqa: E402


class _WrongSizeEmbedder:
    def __init__(self, *a, **k):
        self.stats = {"truncated": 0, "failed": 0}

    def embed(self, text):
        return [1.0, 0.0, 0.0]

    def embed_batch(self, texts):
        return [[1.0, 0.0, 0.0] for _ in texts]


def test_transcript_pass_releases_the_lock_after_a_failed_upsert(tmp_path, monkeypatch):
    db = tmp_path / "vectors.db"
    monkeypatch.setattr(session_end, "DB_PATH", db)
    monkeypatch.setattr(embedder, "Embedder", _WrongSizeEmbedder)
    kept = []

    class _KeptStore(vectorstore.VectorStore):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            kept.append(self)

    monkeypatch.setattr(vectorstore, "VectorStore", _KeptStore)

    transcript = tmp_path / "t.jsonl"
    transcript.write_text("\n".join([
        json.dumps({"type": "user", "message": {"role": "user", "content": "a question"}}),
        json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "an answer"}]}}),
    ]) + "\n")

    result = session_end.vectorize_transcript(transcript)
    assert result["error"], "the wrong-size embedder should have made the upsert fail"
    assert kept, "the transcript pass made no store"
    assert all(st._conn is None for st in kept), "the transcript pass left its store open"

    probe = sqlite3.connect(db, timeout=0.2)
    try:
        probe.execute("BEGIN IMMEDIATE")  # "database is locked" if the failed pass kept the lock
        probe.rollback()
    finally:
        probe.close()


def test_memory_reindex_closes_its_store_after_a_failed_write(tmp_path, monkeypatch):
    mem = tmp_path / "memory"
    mem.mkdir()
    (mem / "a.md").write_text("---\nname: a\ndescription: a test memory\n---\n\nbody text for the test\n")
    db = tmp_path / "vectors.db"
    monkeypatch.setattr(session_end, "MEMORY_DIR", mem)
    monkeypatch.setattr(session_end, "DB_PATH", db)
    monkeypatch.setattr(session_end, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(embedder, "Embedder", _WrongSizeEmbedder)
    kept = []

    class _KeptStore(vectorstore.VectorStore):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            kept.append(self)

    monkeypatch.setattr(vectorstore, "VectorStore", _KeptStore)

    session_end.reindex_changed_memory()
    assert kept, "the memory reindex made no store"
    assert all(st._conn is None for st in kept), "the memory reindex left its store open"
    probe = sqlite3.connect(db, timeout=0.2)
    try:
        probe.execute("BEGIN IMMEDIATE")
        probe.rollback()
    finally:
        probe.close()
