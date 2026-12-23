"""Mirror a live session JSONL into the archive by appending its new bytes.

Claude Code only appends to a session's JSONL, so after the first copy the archive
is a prefix of the live file. Re-copying the whole file at every turn end rewrote
it in full each time: for a 2.3 GB session at ~450 turns a day, about 1 TB of disk
writes a day (Hearth, 2026-12-12). This appends only the bytes past the archive's
end, and falls back to a full copy when the archive is not a prefix (the live file
was truncated or replaced).

Writers are serialized: the Stop hook, the PreCompact hook, the detached watchdog
and /checkpoint all call this for the same archive, and two unserialized appends
both write the same new bytes at the end, duplicating them.
"""

from __future__ import annotations

import os
from pathlib import Path

import oscompat

# Bytes compared at the archive's start and end to confirm it is still a prefix.
TAIL_CHECK = 64 * 1024
_CHUNK = 1 << 20


def mirror(src: Path, dst: Path) -> bool:
    """Bring dst up to date with src. Returns True when bytes were written.

    Up to date (no write): dst has src's size and an mtime no older than src's.
    Append: dst is shorter and its first and last TAIL_CHECK bytes equal the same
    ranges of src. Full copy: anything else, including a missing dst.
    Both write paths copy exactly the size read at the start and stamp the mtime
    read at the start, so bytes written during the copy are taken next call.
    """
    lock = dst.with_name(dst.name + ".lock")  # not *.jsonl: no glob picks it up
    with open(lock, "a", encoding="utf-8", newline="\n") as lk:
        oscompat.lock(lk.fileno())
        return _mirror_locked(src, dst)


def _mirror_locked(src: Path, dst: Path) -> bool:
    st = src.stat()
    try:
        dst_st = dst.stat()
    except FileNotFoundError:
        dst_st = None
    if dst_st is not None:
        if dst_st.st_size == st.st_size and dst_st.st_mtime >= st.st_mtime:
            return False
        if dst_st.st_size < st.st_size and _is_prefix(src, dst, dst_st.st_size):
            try:
                # r+b never creates a file, and the explicit seek writes at the
                # offset that was checked, not at whatever the end is now.
                with open(src, "rb") as fs, open(dst, "r+b") as fd:
                    fs.seek(dst_st.st_size)
                    fd.seek(dst_st.st_size)
                    _copy_n(fs, fd, st.st_size - dst_st.st_size)
            except FileNotFoundError:
                return _full_copy(src, dst, st)
            _stamp(dst, st)
            return True
    return _full_copy(src, dst, st)


def _full_copy(src: Path, dst: Path, st: os.stat_result) -> bool:
    # Copies exactly st.st_size bytes. A crash part-way leaves a true prefix,
    # which the next call completes by appending.
    with open(src, "rb") as fs, open(dst, "wb") as fd:
        _copy_n(fs, fd, st.st_size)
    _stamp(dst, st)
    return True


def _copy_n(fs, fd, left: int) -> None:
    while left > 0:
        buf = fs.read(min(_CHUNK, left))
        if not buf:
            break
        fd.write(buf)
        left -= len(buf)


def _is_prefix(src: Path, dst: Path, dst_size: int) -> bool:
    n = min(TAIL_CHECK, dst_size)
    with open(src, "rb") as fs, open(dst, "rb") as fd:
        for off in {0, dst_size - n}:
            fs.seek(off)
            fd.seek(off)
            if fs.read(n) != fd.read(n):
                return False
    return True


def _stamp(dst: Path, st: os.stat_result) -> None:
    # The mtime src had when we stat'ed it, not its mtime now: if it grew while we
    # copied, it stays newer than the archive and the next call takes the rest.
    os.utime(dst, ns=(st.st_atime_ns, st.st_mtime_ns))
