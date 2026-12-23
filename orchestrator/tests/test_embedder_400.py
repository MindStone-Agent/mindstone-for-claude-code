"""Tests for Embedder._embed_one_safe's error handling (MS4CC#155).

Only an error that says the input was too long halves the input. Any other
HTTP 400 (for example Ollama's runner failing under concurrent requests) is
retried once unchanged and then counted as a failure, never truncated. The
logged error keeps enough of the message to show its cause.
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "hooks"))

import embedder as E  # noqa: E402


class FakeClient:
    """An embeddings client that raises the given errors in order, then answers."""

    def __init__(self, errors):
        self.errors = list(errors)
        self.inputs: list[str] = []
        self.embeddings = SimpleNamespace(create=self._create)

    def _create(self, model, input):  # noqa: A002 - the client's own keyword
        self.inputs.append(input)
        if self.errors:
            raise self.errors.pop(0)
        return SimpleNamespace(data=[SimpleNamespace(embedding=[1.0] * E.DEFAULT_DIMS)])


class Http400(Exception):
    status_code = 400


RUNNER_400 = Http400(
    "Error code: 400 - {'error': 'do embedding request: Post \"http://127.0.0.1:41234/embedding\": "
    "EOF (runner failed under concurrent requests)'}"
)


def _embedder():
    e = E.Embedder.__new__(E.Embedder)
    e.model = "test-model"
    e.stats = {"truncated": 0, "failed": 0}
    return e


TEXT = "x" * 2000


def test_non_length_400_is_retried_once_unchanged_then_succeeds():
    emb = _embedder()
    client = FakeClient([RUNNER_400])
    out = emb._embed_one_safe(client, TEXT)
    assert out == [1.0] * E.DEFAULT_DIMS
    assert client.inputs == [TEXT, TEXT]  # never truncated
    assert emb.stats == {"truncated": 0, "failed": 0}


def test_repeated_non_length_400_fails_without_truncating_and_logs_the_cause(capsys):
    emb = _embedder()
    client = FakeClient([RUNNER_400, RUNNER_400, RUNNER_400])
    out = emb._embed_one_safe(client, TEXT)
    assert out == [0.0] * E.DEFAULT_DIMS
    assert client.inputs == [TEXT, TEXT]  # one retry, then stop
    assert emb.stats == {"truncated": 0, "failed": 1}
    err = capsys.readouterr().err
    assert "runner failed under concurrent requests" in err  # past the old 120-char cut


def test_length_error_still_halves_the_input():
    emb = _embedder()
    client = FakeClient([Http400("Error code: 400 - the input length exceeds the context length")])
    emb._embed_one_safe(client, TEXT)
    assert client.inputs == [TEXT, TEXT[:1000]]
    assert emb.stats["truncated"] == 1


def test_length_phrases_without_a_status_code_still_halve():
    for msg in ("maximum context length is 2048 tokens", "input is too long"):
        emb = _embedder()
        client = FakeClient([Exception(msg)])
        emb._embed_one_safe(client, TEXT)
        assert client.inputs == [TEXT, TEXT[:1000]], msg


def test_non_400_errors_fail_at_once():
    emb = _embedder()
    client = FakeClient([ConnectionError("connection refused")])
    assert emb._embed_one_safe(client, TEXT) == [0.0] * E.DEFAULT_DIMS
    assert client.inputs == [TEXT]
    assert emb.stats == {"truncated": 0, "failed": 1}


def test_a_non_length_400_after_a_length_error_keeps_the_shortened_input():
    emb = _embedder()
    client = FakeClient([Http400("context length exceeded"), RUNNER_400])
    emb._embed_one_safe(client, TEXT)
    assert client.inputs == [TEXT, TEXT[:1000], TEXT[:1000]]
    assert emb.stats["truncated"] == 1


def test_is_length_error_does_not_treat_a_bare_400_as_length():
    assert not E._is_length_error(str(RUNNER_400))
    assert E._is_length_error("Input length exceeds maximum")
