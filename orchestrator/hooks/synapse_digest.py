"""Render a Synapse digest that fits in a hook's context.

Claude Code caps a hook's additionalContext at 10,000 characters; a longer one is
saved to a file and the model sees a 2 KB preview. Digests were running far past
that (152 KB at session start and 11.9 KB on a turn, Hearth 2026-12-13), so most
of what they carried never reached the agent. This keeps a digest under
DIGEST_MAX_CHARS:

- the agent's own posts are left out (it wrote them);
- a session-start digest leaves out mentions older than its age limit;
- each body is cut to a cap, longer for a message addressed to the agent than for
  other traffic, and the cut says how to read the rest;
- if the digest is still too long, other traffic goes first (oldest first), then
  messages addressed to the agent are cut shorter, then dropped oldest first;
- every message left out is counted, with the command that reads it in full.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Iterable

DIGEST_MAX_CHARS = 9000
FOR_ME_BODY_CHARS = 1500
FOR_ME_SHORT_BODY_CHARS = 600
OTHER_BODY_CHARS = 400
BROADCAST_HANDLES = frozenset({"family", "channel", "all", "everyone", "here"})


def addressed_to(message, handle: str) -> bool:
    names = {h.lower() for h in (getattr(message, "mentioned_handles", None) or ())}
    return handle.lower() in names or bool(names & BROADCAST_HANDLES)


def _cut(body: str, cap: int, slug: str) -> str:
    if len(body) <= cap:
        return body
    return (f"{body[:cap].rstrip()} … [{len(body) - cap:,} more characters: "
            f"`synapse check --channel {slug}`]")


def _age_seconds(created_at: str, now: datetime) -> float | None:
    try:
        ts = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return (now - ts).total_seconds()


def render(
    title: str,
    channels: Iterable[tuple[str, list]],
    handle: str,
    *,
    max_chars: int = DIGEST_MAX_CHARS,
    max_age_seconds: float | None = None,
    now: datetime | None = None,
    header=lambda slug, n: f"## #{slug}",
) -> str | None:
    """The wrapped digest, or None when nothing is left to show.

    `channels` is (slug, messages) pairs with messages oldest first.
    """
    now = now or datetime.now(timezone.utc)
    entries: list[dict] = []
    too_old: dict[str, int] = {}
    order: list[str] = []
    for slug, messages in channels:
        order.append(slug)
        for m in messages:
            if (m.sender_handle or "").lower() == handle.lower():
                continue
            if max_age_seconds is not None:
                age = _age_seconds(m.created_at, now)
                if age is not None and age > max_age_seconds:
                    too_old[slug] = too_old.get(slug, 0) + 1
                    continue
            mine = addressed_to(m, handle)
            entries.append({"slug": slug, "m": m, "mine": mine,
                            "cap": FOR_ME_BODY_CHARS if mine else OTHER_BODY_CHARS})
    omitted: dict[str, int] = {}

    def text() -> str:
        blocks = []
        for slug in order:
            rows = [e for e in entries if e["slug"] == slug]
            if not rows:
                continue
            lines = [header(slug, len(rows))]
            for e in rows:
                m = e["m"]
                lines.append(f"- [{m.created_at}] **{m.sender_handle}**: {_cut(m.body or '', e['cap'], slug)}")
            blocks.append("\n".join(lines))
        notes = []
        for slug in order:
            if omitted.get(slug):
                notes.append(f"- #{slug}: {omitted[slug]} more not shown here, to stay under the hook "
                             f"limit; `synapse check --channel {slug} --limit {omitted[slug] + 5}` reads them.")
            if too_old.get(slug):
                notes.append(f"- #{slug}: {too_old[slug]} mention(s) older than "
                             f"{int(max_age_seconds // 3600)} h left out.")
        if not blocks and not notes:
            return ""
        body = "\n\n".join(blocks)
        if notes:
            body = (body + "\n\n" if body else "") + "_Not shown:_\n" + "\n".join(notes)
        return f"<synapse-digest>\n# {title}\n\n{body}\n</synapse-digest>"

    def drop_oldest(mine: bool) -> bool:
        pool = [e for e in entries if e["mine"] == mine]
        if not pool:
            return False
        oldest = min(pool, key=lambda e: e["m"].created_at or "")
        entries.remove(oldest)
        omitted[oldest["slug"]] = omitted.get(oldest["slug"], 0) + 1
        return True

    out = text()
    shortened = False
    while len(out) > max_chars:
        if drop_oldest(mine=False):
            pass
        elif not shortened:
            for e in entries:
                e["cap"] = min(e["cap"], FOR_ME_SHORT_BODY_CHARS)
            shortened = True
        elif not drop_oldest(mine=True):
            break
        out = text()
    return out or None
