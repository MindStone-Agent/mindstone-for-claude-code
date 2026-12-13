"""Mirror a live session JSONL into the archive by appending its new bytes.

Claude Code only appends to a session's JSONL, so after the first copy the archive
is a prefix of the live file. Re-copying the whole file at every turn end rewrote
it in full each time: for a 2.3 GB session at ~450 turns a day, about 1 TB of disk
writes a day (Hearth, 2026-12-12). This appends only the bytes past the archive's
end, and falls back to a full copy when the archive is not a prefix (the live file
was truncated or replaced).
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

# Bytes compared at the archive's end to confirm it is still a prefix of the live file.
TAIL_CHECK = 64 * 1024
_CHUNK = 1 << 20


def mirror(src: Path, dst: Path) -> bool:
    """Bring dst up to date with src. Returns True when bytes were written.

    Up to date (no write): dst has src's size and an mtime no older than src's.
    Append: dst is shorter and its last TAIL_CHECK bytes equal the same range of src.
    Full copy: anything else, including a missing dst.
    """
    st = src.stat()
    if dst.exists():
        dst_st = dst.stat()
        if dst_st.st_size == st.st_size and dst_st.st_mtime >= st.st_mtime:
            return False
        if dst_st.st_size < st.st_size and _is_prefix(src, dst, dst_st.st_size):
            with open(src, "rb") as fs, open(dst, "ab") as fd:
                fs.seek(dst_st.st_size)
                left = st.st_size - dst_st.st_size  # stop at the size we stat'ed
                while left > 0:
                    buf = fs.read(min(_CHUNK, left))
                    if not buf:
                        break
                    fd.write(buf)
                    left -= len(buf)
            _stamp(dst, st)
            return True
    shutil.copy2(src, dst)
    _stamp(dst, st)
    return True


def _is_prefix(src: Path, dst: Path, dst_size: int) -> bool:
    n = min(TAIL_CHECK, dst_size)
    if n == 0:
        return True
    with open(src, "rb") as fs, open(dst, "rb") as fd:
        fs.seek(dst_size - n)
        fd.seek(dst_size - n)
        return fs.read(n) == fd.read(n)


def _stamp(dst: Path, st: os.stat_result) -> None:
    # The mtime src had when we stat'ed it, not its mtime now: if it grew while we
    # copied, it stays newer than the archive and the next call takes the rest.
    os.utime(dst, ns=(st.st_atime_ns, st.st_mtime_ns))
