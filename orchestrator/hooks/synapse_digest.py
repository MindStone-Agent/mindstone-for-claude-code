"""Render a Synapse digest that fits in a hook's context.

Claude Code caps a hook's additionalContext at 10,000 characters; a longer one is
saved to a file and the model sees a 2 KB preview. Digests were running far past
that (152 KB at session start and 11.9 KB on a busy turn, Hearth 2026-12-13), so
most of what they carried never reached the agent. This keeps a digest under
DIGEST_MAX_CHARS, counted in UTF-16 code units as Claude Code (JavaScript) counts:

- the agent's own posts are left out (it wrote them);
- a session-start digest leaves out mentions older than its age limit;
- each body is cut to a cap, longer for a message addressed to the agent than for
  other traffic, and the cut gives the exact command that prints that message;
- if the digest is still too long: other traffic goes first (oldest first), then
  messages addressed to the agent are cut shorter, then to a one-line stub, and
  only then dropped, oldest first;
- everything left out is counted per channel (how many were addressed to the
  agent, how many were too old) with a `check --since` command that prints exactly
  those messages again. The hooks have already moved their cursors past them, so
  that command is the way back.

A digest never raises past `render`'s caller: the hooks catch, print a short
fallback, and keep their cursors (see the hooks).
"""

from __future__ import annotations

import sys
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable

DIGEST_MAX_CHARS = 9000
FOR_ME_BODY_CHARS = 1500
FOR_ME_SHORT_BODY_CHARS = 600
FOR_ME_STUB_CHARS = 120
OTHER_BODY_CHARS = 400
MAX_NOTE_LINES = 12
BROADCAST_HANDLES = frozenset({"family", "channel", "all", "everyone", "here"})

# No `synapse` binary is installed; this is the runnable form, from the install root.
_ROOT = Path(__file__).resolve().parents[2]
CHECK_COMMAND = f"cd {_ROOT} && orchestrator/.venv/bin/python -m orchestrator.integrations.synapse check"


def units(s: str) -> int:
    """Length as Claude Code (JavaScript) counts it: UTF-16 code units."""
    return len(s.encode("utf-16-le", "surrogatepass")) // 2


def addressed_to(message, handle: str) -> bool:
    names = {str(h).lower() for h in (getattr(message, "mentioned_handles", None) or ())}
    return handle.lower() in names or bool(names & BROADCAST_HANDLES)


def _is_own(message, handle: str) -> bool:
    # Exact handle, case-insensitive (Synapse handles are lowercase); never a prefix or
    # substring, so "meg" is not "me".
    return str(getattr(message, "sender_handle", "") or "").lower() == handle.lower()


def _parse(created_at) -> datetime | None:
    try:
        ts = datetime.fromisoformat(str(created_at).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


def _just_before(created_at) -> str | None:
    """The --since value that starts at this message: its own timestamp. `check` turns it
    into a cursor that includes every message at exactly that time (cursor_before)."""
    return str(created_at) if _parse(created_at) is not None else None


def _escape(body: str) -> str:
    # A body must not be able to close the digest or open a new one.
    return body.replace("</synapse-digest", "&lt;/synapse-digest").replace("<synapse-digest", "&lt;synapse-digest")


def _cut(body: str, cap: int, pointer: str) -> str:
    if units(body) <= cap:
        return body
    head = body[:cap].rstrip()
    while units(head) > cap:  # astral characters count twice
        head = head[:-1]
    if head.count("```") % 2:
        head += "\n```"  # never leave the rest of the digest inside an open fence
    return f"{head} … [{units(body) - units(head):,} more characters: `check {pointer}`]"


def _age_label(seconds: float) -> str:
    return f"{int(seconds // 3600)} h" if seconds >= 3600 else f"{max(1, int(seconds // 60))} min"


def render(
    title: str,
    channels: Iterable[tuple[str, list]],
    handle: str,
    *,
    max_chars: int = DIGEST_MAX_CHARS,
    max_age_seconds: float | None = None,
    all_addressed: bool = False,
    mentions_only: bool = False,
    now: datetime | None = None,
    header=lambda slug, n: f"## #{slug}",
) -> str | None:
    """The wrapped digest, or None when nothing is left to show.

    `channels` is (slug, messages) pairs, messages oldest first, exactly as fetched.
    `all_addressed`: every message was fetched as a mention of the agent (the server
    resolved groups), so all of them get the longer cap. `mentions_only`: the fetch was
    mentions-only, so the recovery command adds --mentions.
    """
    now = now or datetime.now(timezone.utc)
    flag = " --mentions" if mentions_only else ""
    entries: list[dict] = []
    fetched: dict[str, list] = {}
    too_old: dict[str, list] = {}
    order: list[str] = []
    for slug, messages in channels:
        order.append(slug)
        fetched[slug] = list(messages)
        for m in messages:
            if _is_own(m, handle):
                continue
            if max_age_seconds is not None:
                ts = _parse(m.created_at)
                if ts is not None and (now - ts).total_seconds() > max_age_seconds:
                    too_old.setdefault(slug, []).append(m)
                    continue
            mine = all_addressed or addressed_to(m, handle)
            entries.append({"slug": slug, "m": m, "mine": mine,
                            "cap": FOR_ME_BODY_CHARS if mine else OTHER_BODY_CHARS})
    dropped: dict[str, list] = {}

    def line(e: dict) -> str:
        m = e["m"]
        since = _just_before(m.created_at)
        pointer = f"--channel {e['slug']}{flag} --since {since} --limit 1" if since else f"--channel {e['slug']}{flag}"
        body = _escape(str(m.body or ""))
        return f"- [{m.created_at}] **{m.sender_handle}**: {_cut(body, e['cap'], pointer)}"

    def notes() -> list[str]:
        out = []
        for slug in order:
            lost = [d["m"] for d in dropped.get(slug, [])] + too_old.get(slug, [])
            if not lost:
                continue
            first = min(lost, key=lambda m: (_parse(m.created_at) or now, str(m.created_at)))
            since = _just_before(first.created_at)
            first_ts = _parse(first.created_at)
            window = sum(1 for m in fetched[slug]
                         if first_ts is None or (_parse(m.created_at) or now) >= first_ts)
            cmd = (f"`check --channel {slug}{flag} --since {since} --limit {window + 5}`" if since
                   else f"`check --channel {slug}{flag} --limit {len(fetched[slug]) + 5}`")
            parts = []
            if dropped.get(slug):
                mine = sum(1 for d in dropped[slug] if d["mine"])
                parts.append(f"{len(dropped[slug])} left out to stay under the hook limit"
                             + (f" ({mine} addressed to you)" if mine else ""))
            if too_old.get(slug):
                parts.append(f"{len(too_old[slug])} older than {_age_label(max_age_seconds)}")
            out.append(f"- #{slug}: {'; '.join(parts)}. {cmd} prints them.")
        if len(out) > MAX_NOTE_LINES:
            total = sum(len(v) for v in dropped.values())
            mine = sum(1 for v in dropped.values() for d in v if d["mine"])
            old = sum(len(v) for v in too_old.values())
            out = out[:MAX_NOTE_LINES] + [
                f"- and {len(out) - MAX_NOTE_LINES} more channels: {total} left out in all "
                f"({mine} addressed to you), {old} too old."]
        return out

    def text() -> str:
        blocks = []
        for slug in order:
            rows = [e for e in entries if e["slug"] == slug]
            if rows:
                blocks.append("\n".join([header(slug, len(rows))] + [line(e) for e in rows]))
        n = notes()
        if not blocks and not n:
            return ""
        body = "\n\n".join(blocks)
        if n:
            body = (body + "\n\n" if body else "") + "_Not shown here:_\n" + "\n".join(n)
        return (f"<synapse-digest>\n# {title}\n\n"
                f"_`check` below means: `{CHECK_COMMAND}`_\n\n{body}\n</synapse-digest>")

    def drop_oldest(mine: bool) -> bool:
        pool = [e for e in entries if e["mine"] == mine]
        if not pool:
            return False
        oldest = min(pool, key=lambda e: (_parse(e["m"].created_at) or now, str(e["m"].created_at)))
        entries.remove(oldest)
        dropped.setdefault(oldest["slug"], []).append(oldest)
        return True

    out = text()
    stage = 0
    while units(out) > max_chars:
        if drop_oldest(mine=False):
            pass
        elif stage < 2:
            cap = (FOR_ME_SHORT_BODY_CHARS, FOR_ME_STUB_CHARS)[stage]  # shorter, then a stub
            for e in entries:
                e["cap"] = min(e["cap"], cap)
            stage += 1
        elif not drop_oldest(mine=True):
            break
        out = text()
    if units(out) > max_chars:
        # Notes, slugs or handles alone overflow: a bounded summary instead.
        total = sum(len(v) for v in fetched.values())
        out = (f"<synapse-digest>\n# {title}\n\n{total} message(s) across {len(order)} channel(s) are "
               f"too many to show here; `{CHECK_COMMAND} --channel <slug>{flag}` prints them per "
               f"channel.\n</synapse-digest>")
    return out or None


def render_or_fallback(title: str, channels: Iterable[tuple[str, list]], handle: str, **kw) -> str | None:
    """render(), but a rendering error still tells the agent how many messages it missed
    and how to read them: the hooks have already moved their cursors past them."""
    channels = list(channels)
    try:
        return render(title, channels, handle, **kw)
    except Exception:
        traceback.print_exc(file=sys.stderr)
        n = sum(len(msgs) for _slug, msgs in channels)
        if not n:
            return None
        flag = " --mentions" if kw.get("mentions_only") else ""
        slugs = ", ".join(f"#{slug}" for slug, msgs in channels if msgs)
        return (f"<synapse-digest>\n# {title}\n\n{n} new message(s) on {slugs} could not be rendered; "
                f"`{CHECK_COMMAND} --channel <slug>{flag}` prints them.\n</synapse-digest>")
