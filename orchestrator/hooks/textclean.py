"""Text clean-up shared by the embedder and the vector store."""

from __future__ import annotations

import codecs
import os
from pathlib import Path

WINDOWS = os.name == "nt"


def no_lone_surrogates(text: str) -> str:
    """Join surrogate pairs and replace any unpaired surrogate with U+FFFD.

    A transcript line cut inside an emoji's JSON escape decodes to an unpaired
    UTF-16 surrogate. Neither the embedder nor SQLite can encode that as UTF-8:
    before this, the embedder fell back to a zero vector and the upsert raised
    mid-transaction, leaving the write lock held (2026-12-12). A pair held as two
    separate code points is joined back into its character.
    """
    try:
        text.encode("utf-8")
        return text
    except UnicodeEncodeError:
        return text.encode("utf-16", "surrogatepass").decode("utf-16", "replace")


def _legacy_codec() -> str:
    """The encoding an older version saved with on this machine: Windows' ANSI code page. That is
    cp1252 only in Western locales (cp1250, cp1251, cp932 and others elsewhere)."""
    if WINDOWS:
        try:
            import ctypes
            name = f"cp{ctypes.windll.kernel32.GetACP()}"
            if codecs.lookup(name).name != "utf-8":  # 65001: this Windows is set to UTF-8
                return name
        except (AttributeError, ImportError, LookupError, OSError):
            pass
    return "cp1252"


def read_user_text(path: Path) -> str:
    """Text a person, or an older version on Windows, may have saved in this machine's old code page.

    Everything is written as UTF-8 now, but on Windows the default used to be the ANSI code page, and
    strict UTF-8 stops at its first dash or accented letter: a rule was skipped, or the session
    started without its memory. A line that isn't UTF-8 is read in the old code page, line by line,
    because a log can hold both (one line holding both is read as the old code page). NUL bytes
    at the end, which a crash can leave, are dropped; with NULs anywhere else, or
    a UTF-16 byte order mark, it isn't text in either, so it still raises.
    A byte order mark is dropped, since it hid a memory's frontmatter. Newlines as in Path.read_text."""
    data = path.read_bytes()
    utf16 = data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE))
    if not utf16:
        data = data.rstrip(b"\0")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        if utf16 or b"\0" in data:
            raise
        old, lines = _legacy_codec(), []
        for line in data.split(b"\n"):
            try:
                lines.append(line.decode("utf-8"))
            except UnicodeDecodeError:
                lines.append(line.decode(old, "replace"))
        text = "\n".join(lines)
    return text.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
