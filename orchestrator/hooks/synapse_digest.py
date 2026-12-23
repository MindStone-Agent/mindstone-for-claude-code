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
  agent, how many were too old) with a `check --since` command that prints them
  again, starting at the first one left out. The hooks have already moved their
  cursors past them, so that command is the way back.

Rendering errors are caught by render_or_fallback, which prints the count and the
command instead; the cursors have still moved, so the command is still the way back.
Cost: the fit loop is about linear in messages; the hooks fetch at most
limit_per_channel per channel.
"""

from __future__ import annotations

import base64
import bisect
import re
import shlex
import sys
import traceback
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

DIGEST_MAX_CHARS = 9000
FOR_ME_BODY_CHARS = 1500
FOR_ME_SHORT_BODY_CHARS = 600
FOR_ME_STUB_CHARS = 120
OTHER_BODY_CHARS = 400
MAX_NOTE_LINES = 12
MAX_FALLBACK_CHANNELS = 5
SERVER_MAX_LIMIT = 200  # synapse api/routes/messages.py: limit le=200
BROADCAST_HANDLES = frozenset({"family", "channel", "all", "everyone", "here"})

# No `synapse` binary is installed; this is the runnable form, from the install root.
_ROOT = Path(__file__).resolve().parents[2]


def check_command(root: Path) -> str:
    return f"cd {shlex.quote(root.as_posix())} && orchestrator/.venv/bin/python -m orchestrator.integrations.synapse check"


CHECK_COMMAND = check_command(_ROOT)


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


def _since_for(message) -> str | None:
    """The --since value that starts at this message.

    With a UUID id, a server cursor at (its time, its id minus one): `since` is strict on
    (created_at, id), so this includes the message and everything after it, even when
    several messages share its timestamp (synapse api/cursors.py). Otherwise its
    timestamp, which `check` turns into a cursor at that time.
    """
    ts = _parse(getattr(message, "created_at", None))
    if ts is None:
        return None
    try:
        before = uuid.UUID(int=uuid.UUID(str(message.id)).int - 1)
    except (AttributeError, ValueError, TypeError):
        return str(message.created_at)
    raw = f"{ts.isoformat()}|{before}"
    return base64.urlsafe_b64encode(raw.encode("utf-8")).decode("ascii").rstrip("=")


def _order_key(message, now: datetime):
    try:
        mid = uuid.UUID(str(message.id)).int
    except (AttributeError, ValueError, TypeError):
        mid = 0
    return (_parse(getattr(message, "created_at", None)) or now, mid, str(getattr(message, "created_at", "")))


def _identity(message):
    mid = getattr(message, "id", None)
    return ("id", str(mid)) if mid is not None else ("object", id(message))


_TAG = re.compile(r"<\s*(/?)\s*synapse-digest", re.IGNORECASE)
# Every character a reader may take as a line break: str.splitlines' set, so a Python
# consumer's split is covered as well as a model's or grep's.
_BREAKS = re.compile("\r\n|[\r\n\v\f\x1c\x1d\x1e\x85\u2028\u2029]")


def _untag(text: str) -> str:
    # Nothing a sender wrote or the server gave may open or close the digest.
    return _TAG.sub(lambda m: "&lt;" + m.group(1) + "synapse-digest", text)


def _one_line(field) -> str:
    # A server-given field (sender, time, channel name) can't start a line of its own or
    # carry a digest tag (#172). Breaks become spaces; the tag match allows any whitespace
    # between "<", "/" and the name, a break included.
    return _untag(_BREAKS.sub(" ", str(field)))


def _arg(value) -> str:
    # A server-given value inside a suggested command: one line, untagged, and quoted so it
    # stays one argument. Plain channel names and cursors come out unchanged.
    return shlex.quote(_one_line(value))


def _code(text: str) -> str:
    # A code span a server-given backtick can't end early: its fence is one longer than the
    # longest backtick run inside (CommonMark), padded when the text has one. Text with no
    # backtick gets one backtick each side, as before.
    run = max(map(len, re.findall("`+", text)), default=0)
    fence, pad = "`" * (run + 1), " " if run else ""
    return f"{fence}{pad}{text}{pad}{fence}"


def _shown(field) -> str:
    # A server-given field printed beside a suggested command: one line, and a backtick in it
    # is escaped (CommonMark), so it can't pair with the command's fence or a backtick inside it.
    text = _one_line(field)
    return text.replace("\\", "\\\\").replace("`", "\\`") if "`" in text else text


def _escape(body: str) -> str:
    # A body must not close or open the digest, or start a line that reads as another
    # message or channel header: its continuation lines are indented.
    body = _untag(body)
    body = _BREAKS.sub("\n", body)
    return body.replace("\n", "\n    ")


def _cut(body: str, cap: int, pointer: str) -> str:
    if units(body) <= cap:
        return body
    head = body[:cap].rstrip()
    while units(head) > cap:  # astral characters count twice
        head = head[:-1]
    if head.count("```") % 2:
        head += "\n```"  # never leave the rest of the digest inside an open fence
    return f"{head} … [{units(body) - units(head):,} more characters: {_code('check ' + pointer)}]"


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
    _stats: dict | None = None,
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
    # A slug given twice (a channel listed twice in the config) is one channel: its
    # messages are merged by id, so none shows twice and every one keeps its key.
    folded: dict[str, list] = {}
    for slug, messages in channels:
        if slug not in folded:
            folded[slug] = list(messages)
            continue
        seen = {_identity(m) for m in folded[slug]}
        for m in messages:
            if _identity(m) not in seen:
                seen.add(_identity(m))
                folded[slug].append(m)
        folded[slug].sort(key=lambda m: _order_key(m, now))
    order: list[str] = []
    for slug, messages in folded.items():
        order.append(slug)
        fetched[slug] = messages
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
    # Ordering keys are computed once; each channel's keys are kept sorted, so the
    # recovery window is a bisect, not a scan.
    key_of = {id(m): _order_key(m, now) for msgs in fetched.values() for m in msgs}
    sorted_keys = {slug: sorted(key_of[id(m)] for m in fetched[slug]) for slug in order}
    old_first = {slug: min((key_of[id(m)] for m in too_old[slug])) for slug in too_old}
    old_first_msg = {slug: min(too_old[slug], key=lambda m: key_of[id(m)]) for slug in too_old}
    drop_first: dict[str, dict] = {}

    def line(e: dict) -> str:
        m = e["m"]
        since = _since_for(m)
        pointer = f"--channel {_arg(e['slug'])}{flag} --since {_arg(since)} --limit 1" if since else f"--channel {_arg(e['slug'])}{flag}"
        return f"- [{_shown(m.created_at)}] **{_shown(m.sender_handle)}**: {_cut(_escape(str(m.body or '')), e['cap'], pointer)}"

    def notes() -> list[str]:
        out = []
        for slug in order:
            if not dropped.get(slug) and not too_old.get(slug):
                continue
            cands = []
            if slug in drop_first:
                cands.append((key_of[id(drop_first[slug]["m"])], drop_first[slug]["m"]))
            if slug in old_first:
                cands.append((old_first[slug], old_first_msg[slug]))
            start, first = min(cands, key=lambda c: c[0])
            since = _since_for(first)
            window = len(sorted_keys[slug]) - bisect.bisect_left(sorted_keys[slug], start)
            limit = min(window + 5, SERVER_MAX_LIMIT)
            cmd = _code(f"check --channel {_arg(slug)}{flag} --since {_arg(since)} --limit {limit}" if since
                        else f"check --channel {_arg(slug)}{flag} --limit {min(len(fetched[slug]) + 5, SERVER_MAX_LIMIT)}")
            parts = []
            if dropped.get(slug):
                mine = sum(1 for d in dropped[slug] if d["mine"])
                parts.append(f"{len(dropped[slug])} left out to stay under the hook limit"
                             + (f" ({mine} addressed to you)" if mine else ""))
            if too_old.get(slug):
                parts.append(f"{len(too_old[slug])} older than {_age_label(max_age_seconds)}")
            more = " (more than one page: run it again with the --since it prints)" if window + 5 > SERVER_MAX_LIMIT else ""
            out.append(f"- #{_shown(slug)}: {'; '.join(parts)}. {cmd} prints them, starting at the first left out{more}.")
        if len(out) > MAX_NOTE_LINES:
            total = sum(len(v) for v in dropped.values())
            mine = sum(1 for v in dropped.values() for d in v if d["mine"])
            old = sum(len(v) for v in too_old.values())
            out = out[:MAX_NOTE_LINES] + [
                f"- and {len(out) - MAX_NOTE_LINES} more channels: {total} left out in all "
                f"({mine} addressed to you), {old} too old."]
        return out

    preamble = f"<synapse-digest>\n# {title}\n\n_`check` below means: `{CHECK_COMMAND}`_\n\n"
    closing = "\n</synapse-digest>"
    live = lambda: (e for e in entries if not e.get("gone"))  # noqa: E731

    def text() -> str:
        blocks = []
        by_slug: dict[str, list] = {}
        for e in live():
            by_slug.setdefault(e["slug"], []).append(e)
        for slug in order:
            rows = by_slug.get(slug)
            if rows:
                blocks.append("\n".join([header(_one_line(slug), len(rows))] + [e["line"] for e in rows]))
        n = notes()
        if not blocks and not n:
            return ""
        body = "\n\n".join(blocks)
        if n:
            body = (body + "\n\n" if body else "") + "_Not shown here:_\n" + "\n".join(n)
        return preamble + body + closing

    # Incremental fit: each entry's rendered line and its length are kept, so a drop costs
    # O(1) plus the notes (O(channels) with bisect); lines are rebuilt only when the caps
    # change, twice at most.
    body_units = 0

    def relines():
        nonlocal body_units
        body_units = 0
        for e in live():
            e["line"] = line(e)
            e["units"] = units(e["line"]) + 1  # the line and the newline before it
            body_units += e["units"]
    relines()
    rows_per = {slug: 0 for slug in order}
    for e in entries:
        rows_per[e["slug"]] += 1
    fixed_units = units(preamble) + units(closing)

    def estimate() -> int:
        """Exactly units(text()): headers are measured with their current row counts, and
        separators are counted as text() joins them."""
        heads = [units(header(_one_line(slug), rows_per[slug])) for slug in order if rows_per[slug]]
        n = notes()
        if not heads and not n:
            return 0
        total = fixed_units + body_units + sum(heads) + 2 * max(0, len(heads) - 1)
        if n:
            total += units("_Not shown here:_\n" + "\n".join(n)) + (2 if heads else 0)
        return total

    pools = {True: sorted((e for e in entries if e["mine"]), key=lambda e: key_of[id(e["m"])], reverse=True),
             False: sorted((e for e in entries if not e["mine"]), key=lambda e: key_of[id(e["m"])], reverse=True)}

    def drop_oldest(mine: bool) -> bool:
        nonlocal body_units
        pool = pools[mine]
        while pool and pool[-1].get("gone"):
            pool.pop()
        if not pool:
            return False
        oldest = pool.pop()
        oldest["gone"] = True
        body_units -= oldest["units"]
        rows_per[oldest["slug"]] -= 1
        dropped.setdefault(oldest["slug"], []).append(oldest)
        # Others go before mine, so the first drop is not always the earliest: keep the minimum.
        cur = drop_first.get(oldest["slug"])
        if cur is None or key_of[id(oldest["m"])] < key_of[id(cur["m"])]:
            drop_first[oldest["slug"]] = oldest
        return True

    stage = 0
    while estimate() > max_chars:
        if drop_oldest(mine=False):
            continue
        if stage < 2:
            cap = (FOR_ME_SHORT_BODY_CHARS, FOR_ME_STUB_CHARS)[stage]  # shorter, then a stub
            for e in live():
                e["cap"] = min(e["cap"], cap)
            relines()
            stage += 1
        elif not drop_oldest(mine=True):
            break
    est = estimate()
    out = text()
    if _stats is not None:
        _stats.update(estimate=est, actual=units(out))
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
        named = [f"#{_shown(_one_line(slug)[:80])}" for slug, msgs in channels if msgs]  # cut, then escape: never split a pair
        slugs = ", ".join(named[:MAX_FALLBACK_CHANNELS]) + (
            f" and {len(named) - MAX_FALLBACK_CHANNELS} more" if len(named) > MAX_FALLBACK_CHANNELS else "")
        return (f"<synapse-digest>\n# {title}\n\n{n} new message(s) on {slugs} could not be rendered; "
                f"`{CHECK_COMMAND} --channel <slug>{flag}` prints them.\n</synapse-digest>")
