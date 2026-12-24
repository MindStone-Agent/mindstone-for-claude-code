"""The transcript archive appends a live session's new bytes instead of re-copying
the whole file at every turn end, and copies in full only when the archive is no
longer a prefix of the live file."""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

import pytest

HOOKS = Path(__file__).resolve().parents[1] / "hooks"
sys.path.insert(0, str(HOOKS))

import pre_compact  # noqa: E402
import session_end  # noqa: E402
import transcript_mirror  # noqa: E402
from transcript_mirror import mirror  # noqa: E402


def _lines(n: int, start: int = 0) -> bytes:
    return b"".join(b'{"i": %d, "pad": "%s"}\n' % (i, b"x" * 40) for i in range(start, start + n))


@pytest.fixture
def no_full_copy(monkeypatch):
    def refuse(*a, **k):
        raise AssertionError("full copy where an append was expected")
    monkeypatch.setattr(transcript_mirror, "_full_copy", refuse)


def test_first_archive_is_a_full_copy(tmp_path):
    src, dst = tmp_path / "live.jsonl", tmp_path / "arch.jsonl"
    src.write_bytes(_lines(50))
    assert mirror(src, dst) is True
    assert dst.read_bytes() == src.read_bytes()


def test_growth_is_appended_in_place(tmp_path, monkeypatch):
    src, dst = tmp_path / "live.jsonl", tmp_path / "arch.jsonl"
    src.write_bytes(_lines(5000))
    mirror(src, dst)
    inode = dst.stat().st_ino
    with src.open("ab") as f:
        f.write(_lines(30, start=5000))
    monkeypatch.setattr(transcript_mirror, "_full_copy", lambda *a, **k: (_ for _ in ()).throw(AssertionError("full copy")))
    assert mirror(src, dst) is True
    assert dst.read_bytes() == src.read_bytes()
    assert dst.stat().st_ino == inode, "the archive was replaced, not appended to"


def test_unchanged_live_file_writes_nothing(tmp_path, no_full_copy):
    src, dst = tmp_path / "live.jsonl", tmp_path / "arch.jsonl"
    src.write_bytes(_lines(10))
    shutil.copyfile(src, dst)
    st = src.stat()
    os.utime(dst, ns=(st.st_atime_ns, st.st_mtime_ns))
    before = dst.stat().st_mtime_ns
    assert mirror(src, dst) is False
    assert dst.stat().st_mtime_ns == before


def test_replaced_live_file_is_copied_in_full(tmp_path):
    src, dst = tmp_path / "live.jsonl", tmp_path / "arch.jsonl"
    src.write_bytes(_lines(100))
    mirror(src, dst)
    src.write_bytes(b'{"other": true}\n' * 400)  # longer, different content
    assert mirror(src, dst) is True
    assert dst.read_bytes() == src.read_bytes()


def test_change_inside_the_checked_tail_is_copied_in_full(tmp_path):
    src, dst = tmp_path / "live.jsonl", tmp_path / "arch.jsonl"
    body = _lines(100)
    src.write_bytes(body)
    mirror(src, dst)
    # Same length up to the archive's end except one byte near it, then growth.
    changed = bytearray(body)
    changed[-10] = ord("Y")
    src.write_bytes(bytes(changed) + _lines(5, start=100))
    assert mirror(src, dst) is True
    assert dst.read_bytes() == src.read_bytes()


def test_truncated_live_file_is_copied_in_full(tmp_path):
    src, dst = tmp_path / "live.jsonl", tmp_path / "arch.jsonl"
    src.write_bytes(_lines(100))
    mirror(src, dst)
    src.write_bytes(_lines(10))
    assert mirror(src, dst) is True
    assert dst.read_bytes() == src.read_bytes()


def test_archive_takes_the_mtime_the_live_file_had_when_read(tmp_path):
    src, dst = tmp_path / "live.jsonl", tmp_path / "arch.jsonl"
    src.write_bytes(_lines(10))
    mirror(src, dst)
    with src.open("ab") as f:
        f.write(_lines(3, start=10))
    st = src.stat()
    mirror(src, dst)
    assert dst.stat().st_mtime_ns == st.st_mtime_ns


def test_growth_while_copying_is_taken_next_time(tmp_path, monkeypatch):
    """Bytes the live file gains after its size is read are left for the next call:
    this call copies up to the size it read and stamps the mtime it read, so the
    live file stays newer than the archive."""
    src, dst = tmp_path / "live.jsonl", tmp_path / "arch.jsonl"
    src.write_bytes(_lines(10))
    mirror(src, dst)
    with src.open("ab") as f:
        f.write(_lines(3, start=10))
    st0 = src.stat()
    real_is_prefix = transcript_mirror._is_prefix

    def is_prefix_then_grow(s, d, n):
        ok = real_is_prefix(s, d, n)
        with src.open("ab") as f:
            f.write(_lines(2, start=13))
        os.utime(src, ns=(st0.st_atime_ns, st0.st_mtime_ns + 1_000_000))
        return ok
    monkeypatch.setattr(transcript_mirror, "_is_prefix", is_prefix_then_grow)
    assert mirror(src, dst) is True
    assert dst.stat().st_size == st0.st_size, "copied past the size it read"
    assert dst.stat().st_mtime_ns == st0.st_mtime_ns, "stamped the live file's later mtime"
    monkeypatch.setattr(transcript_mirror, "_is_prefix", real_is_prefix)
    assert mirror(src, dst) is True
    assert dst.read_bytes() == src.read_bytes()


def test_growth_with_an_unchanged_mtime_is_still_appended(tmp_path, no_full_copy):
    """A filesystem with coarse timestamps can leave the mtime unchanged across a
    write; the size difference alone must bring the archive up to date."""
    src, dst = tmp_path / "live.jsonl", tmp_path / "arch.jsonl"
    src.write_bytes(_lines(10))
    shutil.copyfile(src, dst)
    st = src.stat()
    os.utime(dst, ns=(st.st_atime_ns, st.st_mtime_ns))
    with src.open("ab") as f:
        f.write(_lines(3, start=10))
    os.utime(src, ns=(st.st_atime_ns, st.st_mtime_ns))
    assert mirror(src, dst) is True
    assert dst.read_bytes() == src.read_bytes()


def test_session_end_archive_appends(tmp_path, monkeypatch):
    monkeypatch.setattr(session_end, "TRANSCRIPTS_DIR", tmp_path / "transcripts")
    live = tmp_path / "abc.jsonl"
    live.write_bytes(_lines(200))
    path, copied = session_end.archive_transcript(live)
    assert copied and path.read_bytes() == live.read_bytes()
    with live.open("ab") as f:
        f.write(_lines(4, start=200))
    monkeypatch.setattr(transcript_mirror, "_full_copy", lambda *a, **k: (_ for _ in ()).throw(AssertionError("full copy")))
    path2, copied2 = session_end.archive_transcript(live)
    assert path2 == path and copied2 and path.read_bytes() == live.read_bytes()
    assert session_end.archive_transcript(live) == (path, False)


def test_pre_compact_archive_appends(tmp_path, monkeypatch):
    monkeypatch.setattr(pre_compact, "TRANSCRIPTS_DIR", tmp_path / "transcripts")
    live = tmp_path / "abc.jsonl"
    live.write_bytes(_lines(200))
    dest = pre_compact._archive_transcript(live)
    assert dest.read_bytes() == live.read_bytes()
    with live.open("ab") as f:
        f.write(_lines(4, start=200))
    monkeypatch.setattr(transcript_mirror, "_full_copy", lambda *a, **k: (_ for _ in ()).throw(AssertionError("full copy")))
    assert pre_compact._archive_transcript(live) == dest
    assert dest.read_bytes() == live.read_bytes()


import subprocess  # noqa: E402
import time  # noqa: E402


def test_concurrent_writers_do_not_duplicate_the_new_bytes(tmp_path):
    """Stop, PreCompact, the detached watchdog and /checkpoint can mirror the same
    session at once; each must not append the new bytes a second time."""
    src, dst = tmp_path / "live.jsonl", tmp_path / "arch.jsonl"
    body = _lines(200_000)  # ~12 MB
    script = (
        f"import sys, time; sys.path.insert(0, {str(HOOKS)!r})\n"
        "from pathlib import Path; from transcript_mirror import mirror\n"
        "t0 = float(sys.argv[1])\n"
        "while time.time() < t0: pass\n"
        "mirror(Path(sys.argv[2]), Path(sys.argv[3]))\n"
    )
    for _ in range(5):
        src.write_bytes(body)
        dst.write_bytes(body[: len(body) // 10])
        t0 = time.time() + 0.5
        procs = [subprocess.Popen([sys.executable, "-c", script, str(t0), str(src), str(dst)]) for _ in range(2)]
        for p in procs:
            assert p.wait(timeout=60) == 0
        assert dst.stat().st_size == src.stat().st_size, "new bytes appended twice"
        assert dst.read_bytes() == src.read_bytes()


def test_change_before_the_checked_tail_is_copied_in_full(tmp_path):
    src, dst = tmp_path / "live.jsonl", tmp_path / "arch.jsonl"
    body = _lines(5000)  # ~320 KB, so byte 0 is outside the last 64 KB
    src.write_bytes(body)
    mirror(src, dst)
    src.write_bytes(b"#" + body[1:] + _lines(5, start=5000))
    assert mirror(src, dst) is True
    assert dst.read_bytes() == src.read_bytes()


def test_full_copy_stops_at_the_size_it_read(tmp_path, monkeypatch):
    src, dst = tmp_path / "live.jsonl", tmp_path / "arch.jsonl"
    src.write_bytes(_lines(1000))
    st0 = src.stat()
    real_stat = Path.stat

    def stat_then_grow(self, *a, **k):
        r = real_stat(self, *a, **k)
        if self == src:
            with open(src, "ab") as f:
                f.write(_lines(5, start=1000))
        return r
    monkeypatch.setattr(Path, "stat", stat_then_grow)
    mirror(src, dst)
    monkeypatch.setattr(Path, "stat", real_stat)
    assert dst.stat().st_size == st0.st_size


def test_same_size_rewrite_is_copied_in_full(tmp_path):
    src, dst = tmp_path / "live.jsonl", tmp_path / "arch.jsonl"
    src.write_bytes(_lines(100))
    mirror(src, dst)
    data = bytearray(src.read_bytes()); data[5] = ord("Z")
    src.write_bytes(bytes(data))
    st = dst.stat()
    os.utime(src, ns=(st.st_atime_ns, st.st_mtime_ns + 10**9))
    assert mirror(src, dst) is True
    assert dst.read_bytes() == src.read_bytes()


def test_a_full_copy_takes_the_mtime_the_live_file_had_when_read(tmp_path):
    """The full-copy path stamps like the append path, so a live file rewritten to the
    same size during the copy still reads as newer than the archive."""
    src, dst = tmp_path / "live.jsonl", tmp_path / "arch.jsonl"
    src.write_bytes(_lines(50))
    st = src.stat()
    assert mirror(src, dst) is True
    assert dst.stat().st_mtime_ns == st.st_mtime_ns
