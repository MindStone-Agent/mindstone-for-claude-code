"""The few operating-system calls the engine needs that differ on Windows.

`fcntl` doesn't exist on Windows, and importing it at the top of a hook stopped the hook
before its first line ran: no session context, no archive, no pre-compaction handoff. Hooks
and the Fleet reporter take their locks and start their detached children through this module.
Standard library only, and nothing here runs at import.
"""
from __future__ import annotations

import errno
import os
import subprocess
import sys
import time

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None
    import msvcrt

WINDOWS = os.name == "nt"

# Windows locks a byte range, and while it is held no other handle can read those bytes. The
# locked byte is far past the end of any file locked here, so the content stays readable.
_LOCK_BYTE = 0x7FFFFFFE


def try_lock(fd: int) -> None:
    """Take an exclusive lock on fd, or raise BlockingIOError when another handle holds it.
    Closing the descriptor releases it, on every platform."""
    if fcntl is not None:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return
    pos = os.lseek(fd, 0, os.SEEK_CUR)
    os.lseek(fd, _LOCK_BYTE, os.SEEK_SET)
    try:
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    except OSError as e:
        if e.errno in (errno.EACCES, errno.EDEADLK, getattr(errno, "EDEADLOCK", errno.EDEADLK)):
            raise BlockingIOError(errno.EWOULDBLOCK, "the lock is held") from None
        raise
    finally:
        os.lseek(fd, pos, os.SEEK_SET)


def lock(fd: int) -> None:
    """Take an exclusive lock on fd, waiting for as long as another handle holds it."""
    if fcntl is not None:
        fcntl.flock(fd, fcntl.LOCK_EX)
        return
    while True:
        try:
            return try_lock(fd)
        except BlockingIOError:
            time.sleep(0.01)


def detached() -> dict:
    """Popen keyword arguments for a child that outlives this process and its terminal.
    start_new_session does nothing on Windows, where the child would share this console."""
    if WINDOWS:
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW}
    return {"start_new_session": True}


def utf8_stdio() -> None:
    """Read and write UTF-8 on stdin, stdout and stderr, as Claude Code does. A pipe on Windows
    uses the ANSI code page instead: a dash arrives garbled, and an emoji can't be printed at all.
    Call it first in a script's __main__ block. Each stream keeps its own error handling."""
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure") and (stream.encoding or "").lower().replace("-", "") != "utf8":
            stream.reconfigure(encoding="utf-8", errors=stream.errors)
