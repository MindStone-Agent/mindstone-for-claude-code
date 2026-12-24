"""A lone UTF-16 surrogate in a transcript (a line cut inside an emoji's JSON
escape) must not break a checkpoint: it is replaced before embedding and at the
store's choke point, and a failed upsert can't leave the write lock held.

Needs sqlite_vec (the store's extension); skipped where it isn't installed.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

HOOKS = Path(__file__).resolve().parents[1] / "hooks"
sys.path.insert(0, str(HOOKS))
pytest.importorskip("sqlite_vec")

import indexer  # noqa: E402
import vectorstore  # noqa: E402
from vectorstore import Chunk, VectorStore  # noqa: E402

# Looked up, not imported, so the behavior tests below still run (and fail) on a build without the fix.
no_lone_surrogates = getattr(vectorstore, "no_lone_surrogates", None)

LONE = "\ud83d"  # the high half of an emoji, with no low half after it


def _encodes(text: str) -> bool:
    try:
        text.encode("utf-8")
        return True
    except UnicodeEncodeError:
        return False


def test_helper_replaces_only_unpaired_surrogates():
    assert no_lone_surrogates is not None, "vectorstore.no_lone_surrogates is missing"
    assert no_lone_surrogates("plain ascii") == "plain ascii"
    assert no_lone_surrogates("emoji \U0001F600 kept") == "emoji \U0001F600 kept"
    assert no_lone_surrogates(f"cut {LONE} here") == "cut \ufffd here"  # one replacement, not three
    # A pair held as two separate code points is joined back into the emoji.
    assert no_lone_surrogates("pair \ud83d\ude00 joined") == "pair \U0001F600 joined"


def test_transcript_chunks_carry_no_lone_surrogate():
    # json.dumps writes the lone surrogate as \ud83d, as a cut transcript line has it.
    lines = [
        json.dumps({"type": "user", "message": {"role": "user", "content": f"question {LONE} cut"}}),
        json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "answer"}]}}),
    ]
    chunks = indexer.chunk_transcript("\n".join(lines), "/tmp/t.jsonl")
    assert chunks, "the transcript produced no chunks"
    assert all(_encodes(c.text) for c in chunks)


def test_upsert_accepts_a_lone_surrogate(tmp_path):
    db = tmp_path / "vectors.db"
    store = VectorStore(db)
    store.init_schema()
    dim = store.dim if hasattr(store, "dim") else None
    vec_len = dim or 768
    chunk = Chunk(source_type="transcript", source_path="/tmp/t.jsonl", start_line=1, end_line=1,
                  text=f"turn text {LONE} cut")
    assert store.upsert([chunk], [[1.0] + [0.0] * (vec_len - 1)]) == 1  # non-zero: an all-zero vector is a failed embed, never stored (#113)
    store.close()
    # The lock itself is checked with the store still open, in the rollback test below.
    other = VectorStore(db)
    other.init_schema()
    other.close()


def test_failed_upsert_rolls_back_and_frees_the_lock(tmp_path):
    """A write that fails mid-upsert (here a vector of the wrong size) leaves no
    partial chunk row and no lock, even while the store is still open."""
    import sqlite3
    db = tmp_path / "vectors.db"
    store = VectorStore(db)
    store.init_schema()
    chunk = Chunk(source_type="memory", source_path="/tmp/a.md", start_line=1, end_line=1, text="a memory")
    with pytest.raises(Exception):
        store.upsert([chunk], [[1.0, 0.0, 0.0]])  # non-zero, as an all-zero vector is skipped (#113); the vec table wants the full dimension
    rows = store._conn_or_init().execute("SELECT COUNT(*) FROM chunks WHERE source_path = ?", ("/tmp/a.md",)).fetchone()[0]
    assert rows == 0, f"a failed upsert left {rows} partial row(s)"
    probe = sqlite3.connect(db, timeout=0.2)
    try:
        probe.execute("BEGIN IMMEDIATE")  # raises "database is locked" if the failed write kept the lock
        probe.rollback()
    finally:
        probe.close()
    store.close()
