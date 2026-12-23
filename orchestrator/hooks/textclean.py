"""Text clean-up shared by the embedder and the vector store."""

from __future__ import annotations

from pathlib import Path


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


def read_user_text(path: Path) -> str:
    """Text a person, or an older version on Windows, may have saved in cp1252.

    Everything is written as UTF-8 now, but on Windows the default used to be cp1252, and strict
    UTF-8 stops at its first dash or accented letter: a rule was skipped, or the session started
    without its memory. A line that isn't UTF-8 is read as cp1252, line by line, because a log can
    hold both. A file with NUL bytes isn't text in either, so it still raises. Newlines as in
    Path.read_text."""
    data = path.read_bytes()
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        if b"\0" in data:
            raise
        lines = []
        for line in data.split(b"\n"):
            try:
                lines.append(line.decode("utf-8"))
            except UnicodeDecodeError:
                lines.append(line.decode("cp1252", "replace"))
        text = "\n".join(lines)
    return text.replace("\r\n", "\n").replace("\r", "\n")
