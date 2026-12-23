"""Text clean-up shared by the embedder and the vector store."""

from __future__ import annotations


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
