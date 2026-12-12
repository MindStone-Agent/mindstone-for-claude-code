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
    cleaned = no_lone_surrogates(f"cut {LONE} here")
    assert _encodes(cleaned)
    assert cleaned.startswith("cut ") and cleaned.endswith(" here")
    assert "�" in cleaned


def test_transcript_chunks_carry_no_lone_surrogate():
    # json.dumps writes the lone surrogate as \ud83d, as a cut transcript line has it.
    lines = [
        json.dumps({"type": "user", "message": {"role": "user", "content": f"question {LONE} cut"}}),
        json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "answer"}]}}),
    ]
    chunks = indexer.chunk_transcript("\n".join(lines), "/tmp/t.jsonl")
    assert chunks, "the transcript produced no chunks"
    assert all(_encodes(c.text) for c in chunks)


def test_upsert_with_a_lone_surrogate_leaves_no_lock(tmp_path):
    db = tmp_path / "vectors.db"
    store = VectorStore(db)
    store.init_schema()
    dim = store.dim if hasattr(store, "dim") else None
    vec_len = dim or 768
    chunk = Chunk(source_type="transcript", source_path="/tmp/t.jsonl", start_line=1, end_line=1,
                  text=f"turn text {LONE} cut")
    assert store.upsert([chunk], [[0.0] * vec_len]) == 1
    store.close()
    # A second connection must be able to take the write lock at once.
    other = VectorStore(db)
    other.init_schema()
    other.close()
