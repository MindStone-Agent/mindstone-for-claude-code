"""A successful write is durable after the store closes, and the
embedder never sends a lone surrogate to the client."""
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

LONE = "\ud83d"


class _GoodEmbedder:
    def __init__(self, *a, **k):
        self.stats = {"truncated": 0, "failed": 0}

    def embed_batch(self, texts):
        return [[0.1] * 768 for _ in texts]


def test_transcript_pass_commits_before_it_closes(tmp_path, monkeypatch):
    db = tmp_path / "vectors.db"
    monkeypatch.setattr(session_end, "DB_PATH", db)
    monkeypatch.setattr(embedder, "Embedder", _GoodEmbedder)
    transcript = tmp_path / "t.jsonl"
    transcript.write_text(json.dumps(
        {"type": "user", "message": {"role": "user", "content": f"a question {LONE} cut"}}) + "\n")

    result = session_end.vectorize_transcript(transcript)
    assert result["error"] is None and result["chunks"] >= 1

    fresh = sqlite3.connect(db)  # a new connection sees only committed rows
    try:
        assert fresh.execute("SELECT COUNT(*) FROM chunks").fetchone()[0] == result["chunks"]
    finally:
        fresh.close()


class _RecordingClient:
    def __init__(self):
        self.inputs = []
        self.embeddings = self

    def create(self, model, input):
        items = input if isinstance(input, list) else [input]
        for t in items:
            t.encode("utf-8")  # the real HTTP client raises UnicodeEncodeError here
        self.inputs.extend(items)

        class _D:
            embedding = [0.1] * 768

        class _R:
            data = [_D() for _ in items]

        return _R()


def test_embedder_never_sends_a_lone_surrogate(monkeypatch):
    e = embedder.Embedder()
    client = _RecordingClient()
    monkeypatch.setattr(e, "_client_or_init", lambda: client)
    assert e.embed(f"query {LONE}") == [0.1] * 768
    assert e.embed_batch([f"one {LONE}", "two"]) == [[0.1] * 768] * 2
    assert e.stats["failed"] == 0
    assert all(LONE not in t for t in client.inputs)
