"""/checkpoint step 7 prints OK and exits 0 only when everything it had to index was indexed (#189).

Each test runs the real script in its own process, in a copied engine with its own store, against a
small local embedding server. The failures are real ones: the server refuses, the store is not a
database, the archive can't be read. Needs sqlite_vec and openai; skipped where they aren't installed."""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

pytest.importorskip("sqlite_vec")
pytest.importorskip("openai")

ORCH = Path(__file__).resolve().parents[1]


class _Embeddings(BaseHTTPRequestHandler):
    """An OpenAI-style /embeddings endpoint. It refuses any request that contains the word POISON."""

    def do_POST(self):
        asked = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["input"]
        texts = asked if isinstance(asked, list) else [asked]
        refused = any("POISON" in t for t in texts)
        body = {"error": {"message": "refused"}} if refused else {
            "object": "list", "model": "m", "usage": {"prompt_tokens": 0, "total_tokens": 0},
            "data": [{"object": "embedding", "index": i, "embedding": [0.1] * 768} for i in range(len(texts))]}
        data = json.dumps(body).encode()
        self.send_response(403 if refused else 200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


@pytest.fixture(scope="module")
def server():
    httpd = HTTPServer(("127.0.0.1", 0), _Embeddings)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_port}/v1"
    httpd.shutdown()
    httpd.server_close()


def said(text: str) -> str:
    return json.dumps({"type": "user", "message": {"role": "user", "content": text}}) + "\n"


class Checkpoint:
    def __init__(self, root: Path, url: str):
        self.root, self.url, self.orch = root, url, root / "orchestrator"
        for d in ("hooks", "lib", "integrations", "runbooks"):
            shutil.copytree(ORCH / d, self.orch / d, ignore=shutil.ignore_patterns("__pycache__"))
        (self.orch / "memory").mkdir()
        self.memory = self.orch / "memory" / "feedback_a.md"
        self.write(self.memory, "---\nname: a\ndescription: a rule\n---\n\nthe body of a rule\n")
        for name in ("IDENTITY", "USER", "LOG"):
            self.write(self.orch / f"{name}.md", f"# {name}\n")
        self.db = self.orch / "vectors.db"
        self.archive = self.orch / "transcripts" / "s1.jsonl"
        self.live = root / "claude" / "projects" / "-p" / "s1.jsonl"
        self.live.parent.mkdir(parents=True)
        self.write(self.live, said("a question about the harbor"))

    @staticmethod
    def write(path: Path, text: str) -> None:
        path.write_text(text, encoding="utf-8", newline="\n")

    def run(self, session: str = "s1", before: str = "", url: str | None = None):
        """Run step 7. `before` is code that runs in the same process, ahead of the script."""
        r = self.script("session_end.py", ["--session-id", session], before, url)
        return r.returncode, r.stderr.decode("utf-8", "replace")

    def script(self, name: str, args: list[str], before: str = "", url: str | None = None):
        script = self.orch / "hooks" / name
        code = (f"import sys, runpy; sys.path.insert(0, {str(script.parent)!r})\n{before}\n"
                f"sys.argv = {[str(script), *args]!r}\n"
                f"runpy.run_path({str(script)!r}, run_name='__main__')")
        env = {k: v for k, v in os.environ.items()
               if k not in ("CLAUDE_CODE_SESSION_ID", "CAIRN_WATCHDOG_MODE", "EMBEDDER_API_KEY", "EMBEDDER_MODEL",
                            "PYTHONUTF8", "PYTHONIOENCODING")}  # Windows' own defaults, not UTF-8
        env |= {"CAIRN_CHECKPOINT_MODE": "1", "CLAUDE_CONFIG_DIR": str(self.root / "claude"),
                "EMBEDDER_BASE_URL": url or self.url, "NO_PROXY": "127.0.0.1"}
        return subprocess.run([sys.executable, "-B", "-c", code], capture_output=True, env=env, cwd=self.root,
                              stdin=subprocess.DEVNULL, timeout=120)

    def stored(self, source_type: str) -> int:
        conn = sqlite3.connect(self.db)
        try:
            return conn.execute("SELECT COUNT(*) FROM chunks WHERE source_type = ?", (source_type,)).fetchone()[0]
        finally:
            conn.close()

    def log(self) -> str:
        return (self.orch / "LOG.md").read_text(encoding="utf-8")


@pytest.fixture
def checkpoint(tmp_path, server):
    return Checkpoint(tmp_path, server)


def assert_failed(result: tuple[int, str], reason: str) -> None:
    code, err = result
    assert code == 1, err
    assert "[checkpoint] OK" not in err, err
    assert "Traceback" not in err, err
    assert reason in err, err


def assert_degraded(result: tuple[int, str], reason: str) -> None:
    assert_failed(result, reason)
    verdict = [ln for ln in result[1].splitlines() if ln.startswith("[checkpoint] DEGRADED")]
    assert len(verdict) == 1 and reason in verdict[0], result[1]


# ---------------------------------------------------------------- the normal path

def test_ok_when_everything_was_indexed(checkpoint):
    code, err = checkpoint.run()
    assert code == 0 and "[checkpoint] OK" in err and "DEGRADED" not in err, err
    assert checkpoint.stored("transcript") >= 1 and checkpoint.stored("memory") >= 1
    assert "FAILED" not in checkpoint.log()


def test_ok_when_there_was_nothing_new_to_index(checkpoint):
    checkpoint.run()
    code, err = checkpoint.run()
    assert code == 0 and "[checkpoint] OK" in err and "transcript chunks +0" in err, err


# ---------------------------------------------------------------- the transcript was not indexed

@pytest.mark.parametrize("missing", ["sqlite_vec", "openai_client"])
def test_the_vector_store_is_unavailable(checkpoint, missing):
    before = ("sys.modules['sqlite_vec'] = None" if missing == "sqlite_vec" else
              "import embedder\ndef gone(*a, **k): raise RuntimeError('no client')\nembedder.Embedder.__init__ = gone")
    assert_degraded(checkpoint.run(before=before), "VECTOR STACK UNAVAILABLE")


def test_the_store_is_not_a_database(checkpoint):
    checkpoint.write(checkpoint.db, "this is not a database, " * 200)
    assert_degraded(checkpoint.run(), "transcript not indexed")
    assert "FAILED" in checkpoint.log()


def test_the_transcript_is_not_found(checkpoint):
    assert_failed(checkpoint.run(session="no-such-session"), "no session JSONL found")


def test_the_archive_is_gone_when_it_is_time_to_index(checkpoint):
    gone = ("import transcript_mirror\nreal = transcript_mirror.mirror\n"
            "def mirror(src, dst):\n    copied = real(src, dst); dst.unlink(); return copied\n"
            "transcript_mirror.mirror = mirror")
    assert_degraded(checkpoint.run(before=gone), "transcript not indexed")


def test_the_archive_cannot_be_read(checkpoint):
    """The one that was seen: Permission denied, chunks +0, and OK."""
    denied = ("import pathlib\nreal = pathlib.Path.read_text\n"
              "def read_text(self, *a, **k):\n"
              "    if self.name == 's1.jsonl': raise PermissionError(13, 'Permission denied')\n"
              "    return real(self, *a, **k)\n"
              "pathlib.Path.read_text = read_text")
    assert_degraded(checkpoint.run(before=denied), "Permission denied")
    assert "Permission denied" in checkpoint.log()
    code, err = checkpoint.run()
    assert code == 0 and "[checkpoint] OK" in err and checkpoint.stored("transcript") >= 1, "a rerun recovers: " + err


def test_the_embedder_is_down(checkpoint):
    """The client can be built with no server behind it. Every chunk then fails, with no exception."""
    assert_degraded(checkpoint.run(url="http://127.0.0.1:9/v1"), "transcript chunk(s) failed to embed")
    assert "Checkpoint FAILED to index" in checkpoint.log()


def test_one_transcript_chunk_failed(checkpoint):
    checkpoint.run()
    with checkpoint.live.open("a", encoding="utf-8", newline="\n") as f:
        f.write(said("POISON"))
    assert_degraded(checkpoint.run(), "1 transcript chunk(s) failed to embed")


# ---------------------------------------------------------------- a memory file was not indexed

def test_one_memory_chunk_failed(checkpoint):
    checkpoint.write(checkpoint.memory, "---\nname: a\ndescription: a rule\n---\n\nPOISON\n")
    assert_degraded(checkpoint.run(), "1 memory chunk(s) failed to embed")


def test_a_memory_file_could_not_be_indexed(checkpoint):
    broken = ("import indexer\n"
              "def index_memory_file(self, path): raise RuntimeError('disk full')\n"
              "indexer.Indexer.index_memory_file = index_memory_file")
    assert_degraded(checkpoint.run(before=broken), "feedback_a.md: disk full")


def test_a_memory_file_that_is_not_text(checkpoint):
    checkpoint.memory.write_bytes(b"---\nname: a\n---\n\n\xff\xfe\n")
    assert_degraded(checkpoint.run(), "feedback_a.md: could not be read ('utf-8' codec can't decode")


def test_a_memory_file_that_cannot_be_opened_says_why(checkpoint):
    denied = ("import pathlib\nreal = pathlib.Path.read_text\n"
              "def read_text(self, *a, **k):\n"
              "    if self.name == 'feedback_a.md': raise PermissionError(13, 'Permission denied')\n"
              "    return real(self, *a, **k)\n"
              "pathlib.Path.read_text = read_text")
    assert_degraded(checkpoint.run(before=denied), "feedback_a.md: could not be read ([Errno 13] Permission denied")


def test_a_truncated_chunk_is_counted_and_still_ok(checkpoint):
    """Nothing the chunker makes is over the embedder's limit, so the limit is lowered here."""
    code, err = checkpoint.run(before="import embedder\nembedder.SAFE_INPUT_CHARS = 10")
    assert code == 0 and "[checkpoint] OK" in err, err
    assert "truncated=0" not in err and checkpoint.stored("transcript") >= 1, err


def test_the_store_fails_between_the_two_passes(checkpoint):
    """The transcript was indexed, then the memory pass could not open the store."""
    second = ("import vectorstore\nreal = vectorstore.VectorStore.init_schema\ncalls = []\n"
              "def init_schema(self):\n"
              "    calls.append(1)\n"
              "    if len(calls) > 1: raise RuntimeError('database is locked')\n"
              "    return real(self)\n"
              "vectorstore.VectorStore.init_schema = init_schema")
    assert_degraded(checkpoint.run(before=second), "memory not indexed: database is locked")
    assert checkpoint.stored("transcript") >= 1


# ---------------------------------------------------------------- the next session can read the log

# A platform whose default is not UTF-8, on any machine: a read that names no encoding gets Windows' default.
ANSI_READS = ("import pathlib\nreal = pathlib.Path.read_text\n"
              "def read_text(self, encoding=None, errors=None): return real(self, encoding or 'cp1252', errors)\n"
              "pathlib.Path.read_text = read_text")


@pytest.mark.parametrize("older", [b"", b"### Auto-archive \x97 written on Windows before the log was UTF-8\n"],
                         ids=["new log", "log with an older Windows entry"])
def test_session_start_loads_the_log_after_a_failed_checkpoint(checkpoint, older):
    log = checkpoint.orch / "LOG.md"
    log.write_bytes(b"# Log\n" + older)
    checkpoint.write(checkpoint.db, "this is not a database, " * 200)
    assert_degraded(checkpoint.run(), "transcript not indexed")
    r = checkpoint.script("session_start.py", [], before=ANSI_READS)
    assert r.returncode == 0, r.stderr.decode("utf-8", "replace")
    context = json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"]
    assert "Checkpoint FAILED to index" in context and "DEGRADED BOOT" not in context and "feedback_a" in context
